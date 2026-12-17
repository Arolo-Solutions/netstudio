"""Lab models: integrity rules (constraints, host never changes, denormalised fields)."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.db.transaction import atomic
from django.test import TestCase

from apps.catalog.services import templates
from apps.catalog.tests.helpers import make_template
from apps.labs.models import (
    HostChangeRefused,
    Lab,
    LabShare,
    Link,
    Node,
    NodeConfig,
    NodeVolume,
    PortForward,
)
from apps.labs.tests.helpers import (
    make_app_template,
    make_host,
    make_lab,
    make_node,
    make_team,
    make_user,
)
from apps.operations.models import Operation


def link(lab: Lab, a: Node, a_interface: str, b: Node, b_interface: str) -> Link:
    """Create a link of ``lab``."""
    return Link.objects.create(
        lab=lab, a_node=a, a_interface=a_interface, b_node=b, b_interface=b_interface
    )


class LabTests(TestCase):
    """``Lab``: name rules, host bound for life, subnet per host."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two hosts and an owner."""
        cls.owner = make_user("alice")
        cls.host = make_host()
        cls.other_host = make_host("lab-host-2")

    def test_name_unique_per_host(self) -> None:
        """Two labs of one host cannot share a name; another host can reuse it."""
        make_lab(self.owner, self.host, "dc")
        make_lab(self.owner, self.other_host, "dc")
        clash = Lab(name="dc", owner=self.owner, host=self.host)
        with self.assertRaises(ValidationError) as caught:
            clash.full_clean()
        self.assertIn("name", caught.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            clash.save()

    def test_name_characters(self) -> None:
        """Letters, digits and ``-`` only."""
        # A trailing newline too: ``$`` alone accepts it, and it breaks the start and the
        # downloads named after the lab.
        for name in ("dc_fabric", "dc fabric", "dc.1", "dc-fabric\n"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                Lab(name=name, owner=self.owner, host=self.host).full_clean()
        Lab(name="DC-fabric-2", owner=self.owner, host=self.host).full_clean()

    def test_host_never_changes(self) -> None:
        """Saving a lab with another host is refused."""
        lab = make_lab(self.owner, self.host)
        lab.host = self.other_host
        with self.assertRaises(HostChangeRefused):
            lab.save()
        self.assertEqual(Lab.objects.get(pk=lab.pk).host, self.host)

    def test_host_protected(self) -> None:
        """A host with labs cannot be deleted."""
        make_lab(self.owner, self.host)
        with self.assertRaises(ProtectedError):
            self.host.delete()

    def test_subnet_unique_per_host(self) -> None:
        """Two labs of one host never get the same management subnet."""
        make_lab(self.owner, self.host, "a", mgmt_subnet="172.20.1.0/24")
        make_lab(self.owner, self.other_host, "b", mgmt_subnet="172.20.1.0/24")
        make_lab(self.owner, self.host, "c")
        make_lab(self.owner, self.host, "d")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_lab(self.owner, self.host, "e", mgmt_subnet="172.20.1.0/24")

    def test_defaults(self) -> None:
        """Outbound on, image updates off, empty tags and layout."""
        lab = make_lab(self.owner, self.host, tags=["evpn", "demo"])
        lab.refresh_from_db()
        self.assertTrue(lab.mgmt_outbound)
        self.assertFalse(lab.update_images_at_start)
        self.assertEqual((lab.tags, lab.layout, lab.topology_version), (["evpn", "demo"], {}, 0))


class LabShareTests(TestCase):
    """``LabShare``: exactly one of user and team, once per lab."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab, a user and a team."""
        cls.owner = make_user("alice")
        cls.bob = make_user("bob")
        cls.team = make_team("netops", cls.bob)
        cls.lab = make_lab(cls.owner, make_host())

    def test_user_xor_team(self) -> None:
        """Neither or both is refused."""
        for fields in ({}, {"user": self.bob, "team": self.team}):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), atomic():
                LabShare.objects.create(lab=self.lab, **fields)

    def test_once_per_lab(self) -> None:
        """A user or a team is shared a lab once."""
        LabShare.objects.create(lab=self.lab, user=self.bob)
        LabShare.objects.create(lab=self.lab, team=self.team, access="write")
        for fields in ({"user": self.bob}, {"team": self.team}):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), atomic():
                LabShare.objects.create(lab=self.lab, **fields)


class NodeAndLinkTests(TestCase):
    """``Node`` and ``Link`` constraints; the template is protected."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with a router template and an app template."""
        cls.owner = make_user("alice")
        cls.host = make_host()
        cls.lab = make_lab(cls.owner, cls.host)
        cls.router = make_template()
        cls.app = make_app_template()

    def test_name_unique_per_lab(self) -> None:
        """Two nodes of a lab cannot share a name."""
        make_node(self.lab, self.router, "spine1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_node(self.lab, self.router, "spine1")

    def test_name_characters(self) -> None:
        """Letters, digits and ``-`` only, with no trailing newline."""
        for name in ("spine 1", "spine1\n"):
            with self.subTest(name=name), self.assertRaises(ValidationError) as caught:
                Node(lab=self.lab, template=self.router, name=name).full_clean()
            self.assertIn("name", caught.exception.message_dict)

    def test_mgmt_ipv4_unique_when_set(self) -> None:
        """A fixed address is used once per lab; empty addresses do not clash."""
        make_node(self.lab, self.router, "a", mgmt_ipv4="172.20.1.10")
        make_node(self.lab, self.router, "b")
        make_node(self.lab, self.router, "c")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_node(self.lab, self.router, "d", mgmt_ipv4="172.20.1.10")

    def test_mgmt_forced_on_routers(self) -> None:
        """Routers and firewalls are always on the management network; apps can leave it."""
        router = make_node(self.lab, self.router, "r1", mgmt_on=False)
        app = make_node(self.lab, self.app, "grafana", mgmt_on=False)
        self.assertTrue(Node.objects.get(pk=router.pk).mgmt_on)
        self.assertFalse(Node.objects.get(pk=app.pk).mgmt_on)

    def test_template_protected_and_usage(self) -> None:
        """A template used by a node cannot be deleted; its labs are counted."""
        make_node(self.lab, self.router, "spine1")
        make_node(self.lab, self.router, "spine2")
        usage = templates.usage(self.router)
        self.assertEqual((usage.labs, usage.nodes), ([self.lab.name], 2))
        with self.assertRaises(ProtectedError):
            self.router.delete()

    def test_link_constraints(self) -> None:
        """No link from a node to itself; an interface is used once on each side."""
        a = make_node(self.lab, self.router, "a")
        b = make_node(self.lab, self.router, "b")
        link(self.lab, a, "e1-1", b, "e1-1")
        cases = [
            {"a_node": a, "a_interface": "e1-2", "b_node": a, "b_interface": "e1-3"},
            {"a_node": a, "a_interface": "e1-1", "b_node": b, "b_interface": "e1-2"},
            {"a_node": a, "a_interface": "e1-4", "b_node": b, "b_interface": "e1-1"},
        ]
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), atomic():
                Link.objects.create(lab=self.lab, **fields)

    def test_deleting_a_node_deletes_its_links(self) -> None:
        """Links go with their node."""
        a = make_node(self.lab, self.router, "a")
        b = make_node(self.lab, self.router, "b")
        link(self.lab, a, "e1-1", b, "e1-1")
        b.delete()
        self.assertFalse(Link.objects.exists())


class PortForwardTests(TestCase):
    """``PortForward``: a host port is unique across every lab of the host."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two labs on one host, one on another host, a router node in each."""
        owner = make_user("alice")
        cls.host = make_host()
        router = make_template()
        cls.lab1 = make_lab(owner, cls.host, "lab1")
        cls.lab2 = make_lab(owner, cls.host, "lab2")
        cls.lab3 = make_lab(owner, make_host("lab-host-2"), "lab3")
        cls.n1 = make_node(cls.lab1, router)
        cls.n2 = make_node(cls.lab2, router)
        cls.n3 = make_node(cls.lab3, router)

    def forward(self, node: Node, host_port: int, protocol: str = "tcp", **fields) -> PortForward:
        """Create a rule on ``node`` port 22."""
        return PortForward.objects.create(
            lab=node.lab, node=node, node_port=22, protocol=protocol, host_port=host_port, **fields
        )

    def test_host_copied_from_lab(self) -> None:
        """``host`` is the lab host."""
        self.assertEqual(self.forward(self.n1, 20022).host, self.host)

    def test_port_unique_across_labs_of_a_host(self) -> None:
        """Another lab of the host cannot take the port, pending or not; udp and others can."""
        self.forward(self.n1, 20022, status=PortForward.Status.PENDING_REMOVE)
        self.forward(self.n2, 20022, protocol="udp")
        self.forward(self.n3, 20022)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.forward(self.n2, 20022)

    def test_port_range(self) -> None:
        """Host ports below 1024 are refused by the database."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.forward(self.n1, 80)

    def test_pending_count_and_node_delete(self) -> None:
        """Pending rules are counted; deleting the node frees its ports."""
        self.forward(self.n1, 20022, status=PortForward.Status.DEPLOYED)
        self.forward(self.n1, 20023)
        self.forward(self.n1, 20024, status=PortForward.Status.PENDING_REMOVE)
        self.assertEqual(self.lab1.pending_forward_changes, 2)
        self.n1.delete()
        self.assertFalse(PortForward.objects.filter(host_port__in=[20022, 20023]).exists())


class NodeVolumeTests(TestCase):
    """``NodeVolume``: Docker name from ids, only on apps, kept without its node."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An app node and a router node."""
        cls.lab = make_lab(make_user("alice"), make_host())
        cls.app = make_node(cls.lab, make_app_template(), "grafana")
        cls.router = make_node(cls.lab, make_template(), "spine1")

    def test_docker_name_from_ids(self) -> None:
        """``netstudio-<lab id>-<volume id>``, the lab copied from the node."""
        volume = NodeVolume.objects.create(node=self.app, name="data", path="/var/lib/grafana")
        self.assertEqual(volume.lab, self.lab)
        self.assertEqual(volume.docker_name, f"netstudio-{self.lab.pk}-{volume.pk}")
        self.assertEqual(NodeVolume.objects.get(pk=volume.pk).docker_name, volume.docker_name)
        self.app.name = "grafana2"
        self.app.save()
        volume.save()
        self.assertEqual(NodeVolume.objects.get(pk=volume.pk).docker_name, volume.docker_name)

    def test_only_on_apps_and_path_rules(self) -> None:
        """A router has no volume; ``/`` and relative paths are refused."""
        with self.assertRaises(ValidationError) as caught:
            NodeVolume(node=self.router, lab=self.lab, name="data", path="/data").full_clean()
        self.assertIn("node", caught.exception.message_dict)
        for path in ("/", "data", "/a/../b"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                NodeVolume(node=self.app, lab=self.lab, name="x", path=path).full_clean()

    def test_unique_name_and_path_per_node(self) -> None:
        """Name and path are unique on the node, not once it is detached from it."""
        NodeVolume.objects.create(node=self.app, name="data", path="/data")
        for fields in ({"name": "data", "path": "/other"}, {"name": "other", "path": "/data"}):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), atomic():
                NodeVolume.objects.create(node=self.app, **fields)
        NodeVolume.objects.create(lab=self.lab, name="data", path="/data")

    def test_kept_when_node_deleted(self) -> None:
        """Deleting the node keeps the row, without node, for the removal on the host."""
        volume = NodeVolume.objects.create(node=self.app, name="data", path="/data")
        self.app.delete()
        volume.refresh_from_db()
        self.assertIsNone(volume.node)
        self.assertEqual(volume.lab, self.lab)


class NodeConfigTests(TestCase):
    """``NodeConfig``: one version number per node; the node startup version is cleared."""

    def test_versions(self) -> None:
        """A version number is used once per node; deleting it clears ``startup_version``."""
        lab = make_lab(make_user("alice"), make_host())
        node = make_node(lab, make_template())
        config = NodeConfig.objects.create(
            node=node, version=1, content="x", sha256="0" * 64, origin=NodeConfig.Origin.STOP
        )
        node.startup_choice = Node.StartupChoice.VERSION
        node.startup_version = config
        node.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            NodeConfig.objects.create(node=node, version=1, sha256="1" * 64, origin="manual")
        config.delete()
        node.refresh_from_db()
        self.assertIsNone(node.startup_version)


class OperationIndexTests(TestCase):
    """One active lab operation and one active Git operation per lab."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab."""
        cls.lab = make_lab(make_user("alice"), make_host())

    def create(self, kind: str, status: str = Operation.Status.QUEUED) -> Operation:
        """Create an operation of ``kind`` on the lab."""
        return Operation.objects.create(kind=kind, lab=self.lab, host=self.lab.host, status=status)

    def test_one_lab_operation(self) -> None:
        """A second active lab operation is refused; a finished one does not count."""
        self.create(Operation.Kind.LAB_START, Operation.Status.SUCCEEDED)
        self.create(Operation.Kind.LAB_STOP, Operation.Status.WAITING_USER)
        for kind in (Operation.Kind.LAB_START, Operation.Kind.TOPOLOGY_SAVE):
            with self.subTest(kind=kind), self.assertRaises(IntegrityError), transaction.atomic():
                self.create(kind)

    def test_git_operation_beside_lab_operation(self) -> None:
        """A Git operation runs beside a lab operation, but only one Git operation at a time."""
        self.create(Operation.Kind.LAB_START, Operation.Status.RUNNING)
        self.create(Operation.Kind.GIT_PUSH, Operation.Status.RUNNING)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create(Operation.Kind.GIT_PULL)

    def test_lab_delete_keeps_activity(self) -> None:
        """Deleting a lab keeps its operations, without the lab."""
        operation = self.create(Operation.Kind.LAB_DELETE, Operation.Status.SUCCEEDED)
        self.lab.delete()
        operation.refresh_from_db()
        self.assertIsNone(operation.lab)
