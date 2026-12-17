"""Manage takes over the Docker volumes of a lab started by hand.

The named volumes of the app nodes of the topology file become volumes of the new lab that
adopt the Docker volume of the host (its data), when NetStudio saw it there and no other
volume owns it; the others start empty, with a warning.
"""

from django.test import TestCase
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.tests.helpers import make_template
from apps.daemonapi.payloads import read_host_topology
from apps.hosts.models import OrphanVolume, UnmanagedLab
from apps.hosts.services.manage import build_proposal, host_volumes, manage
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.hosts.tests.test_manage import run_read
from apps.labs.models import Lab, NodeVolume
from apps.labs.services.clab import HostVolumes, import_lab, parse_clab_yaml
from apps.labs.tests.helpers import make_app_template, make_lab, make_node
from apps.operations.models import Operation

TOPOLOGY = """name: jeje
topology:
  nodes:
    collector1:
      kind: linux
      image: grafana/grafana:12.1.0
      volumes:
        - netstudio-17-18:/app/storage
    collector1-db:
      kind: linux
      image: grafana/grafana:12.1.0
      volumes:
        - netstudio-17-19:/var/lib/postgresql:ro
        - /srv/host-folder:/srv/data
    r1:
      kind: nokia_srlinux
      volumes:
        - netstudio-17-20:/data
  links: []
"""


class ManageVolumesTests(TestCase):
    """The volumes of the nodes of the topology, at the parse and at the Manage."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host with two orphan volumes of the lab 17 (deleted) and an app and a router."""
        cls.user = make_user("lu", Role.LAB_USER)
        cls.host = make_host("hand-host", mgmt_pool="172.22.0.0/16")
        enroll(cls.host)
        make_app_template()
        make_template()
        cls.seen = timezone.now()
        for name, size in (("netstudio-17-18", 4096), ("netstudio-17-19", None)):
            OrphanVolume.objects.create(
                host=cls.host, name=name, lab_id=17, size_bytes=size, seen_at=cls.seen
            )

    def parse(self, text: str = TOPOLOGY, volumes: HostVolumes | None = None):
        """Parse ``text`` as Manage does, with the volumes of the host."""
        return parse_clab_yaml(text, None, volumes=volumes or host_volumes(self.host))

    def create(self, result) -> Lab:
        """Create the lab of ``result`` on the host."""
        lab = Lab(name="jeje", host=self.host, owner=self.user)
        import_lab(result, lab, self.user)
        return lab

    def test_existing_volume_is_adopted(self) -> None:
        """The volume of the host is the volume of the node: name, size, active, on the host."""
        result = self.parse()
        lab = self.create(result)
        volume = NodeVolume.objects.get(lab=lab, node__name="collector1")
        self.assertEqual(volume.docker_name, "netstudio-17-18")
        self.assertEqual((volume.name, volume.path), ("netstudio-17-18", "/app/storage"))
        self.assertEqual(volume.status, NodeVolume.Status.ACTIVE)
        self.assertEqual(volume.size_bytes, 4096)
        self.assertIsNotNone(volume.created_on_host_at)
        # Size not counted by Docker: unknown, still adopted.
        second = NodeVolume.objects.get(lab=lab, node__name="collector1-db")
        self.assertEqual(second.docker_name, "netstudio-17-19")
        self.assertIsNone(second.size_bytes)
        self.assertEqual(second.path, "/var/lib/postgresql")
        self.assertEqual([item.adopted for item in result.volumes], [True, True])
        # An adopted volume is no longer an orphan of the host.
        self.assertFalse(OrphanVolume.objects.filter(host=self.host).exists())

    def test_adopted_volume_is_mounted_by_its_name(self) -> None:
        """The generated file mounts the Docker volume of the host, so its data is there."""
        from apps.labs.services.clab import render_clab_yaml

        lab = self.create(self.parse())
        text = render_clab_yaml(lab)
        self.assertIn("netstudio-17-18:/app/storage", text)

    def test_absent_volume_is_new_and_warned(self) -> None:
        """A volume NetStudio never saw on the host starts empty, with a NetStudio name."""
        OrphanVolume.objects.filter(name="netstudio-17-18").delete()
        result = self.parse()
        warning = next(n for n in result.warnings if "netstudio-17-18" in n.title)
        self.assertIn("a new empty volume is created", warning.title)
        self.assertIn("absent from the host", warning.detail)
        lab = self.create(result)
        volume = NodeVolume.objects.get(lab=lab, node__name="collector1")
        self.assertEqual(volume.docker_name, f"netstudio-{lab.pk}-{volume.pk}")
        self.assertIsNone(volume.created_on_host_at)
        self.assertEqual(volume.path, "/app/storage")
        self.assertFalse(result.volumes[0].adopted)

    def test_volume_of_another_lab_is_not_adopted(self) -> None:
        """A Docker name owned by a volume of a lab is not taken a second time."""
        other = make_lab(self.user, self.host, "other")
        node = make_node(other, make_app_template(), "grafana")
        NodeVolume.objects.create(node=node, name="x", path="/x", docker_name="netstudio-17-18")
        result = self.parse()
        self.assertFalse(result.volumes[0].adopted)
        self.assertIn("already used", result.volumes[0].reason)
        lab = self.create(result)
        volume = NodeVolume.objects.get(lab=lab, node__name="collector1")
        self.assertNotEqual(volume.docker_name, "netstudio-17-18")
        self.assertEqual(NodeVolume.objects.filter(docker_name="netstudio-17-18").count(), 1)

    def test_taken_meanwhile_is_checked_at_the_import(self) -> None:
        """Another lab adopts the volume after the dialog: the import makes a new one."""
        result = self.parse()
        other = make_lab(self.user, self.host, "other")
        NodeVolume.objects.create(
            node=make_node(other, make_app_template(), "grafana"),
            name="x",
            path="/x",
            docker_name="netstudio-17-18",
        )
        lab = self.create(result)
        volume = NodeVolume.objects.get(lab=lab, node__name="collector1")
        self.assertNotEqual(volume.docker_name, "netstudio-17-18")
        self.assertTrue(any("already used by another lab" in str(n) for n in result.warnings))

    def test_one_volume_for_two_nodes(self) -> None:
        """The same Docker volume mounted by two nodes is adopted once."""
        text = TOPOLOGY.replace("netstudio-17-19:/var", "netstudio-17-18:/var")
        result = self.parse(text)
        self.assertEqual([item.adopted for item in result.volumes], [True, False])

    def test_router_has_no_volume(self) -> None:
        """A router keeps the warning, and no volume is made for it."""
        result = self.parse()
        warning = next(n for n in result.warnings if n.title == "volumes: ignored on r1")
        self.assertIn("Only apps have volumes", warning.detail)
        lab = self.create(result)
        self.assertFalse(NodeVolume.objects.filter(lab=lab, node__name="r1").exists())

    def test_host_path_is_reported(self) -> None:
        """A host folder is not a named volume: warned, not imported."""
        result = self.parse()
        warning = next(n for n in result.warnings if n.title == "volumes: ignored on collector1-db")
        self.assertIn("/srv/host-folder:/srv/data", warning.detail)
        self.assertNotIn("netstudio-17-19", warning.detail)

    def test_simple_import_is_unchanged(self) -> None:
        """Without the volumes of a host, the entries are reported and nothing is made."""
        result = parse_clab_yaml(TOPOLOGY)
        titles = [n.title for n in result.warnings]
        for node in ("collector1", "collector1-db", "r1"):
            self.assertIn(f"volumes: ignored on {node}", titles)
        warning = next(n for n in result.warnings if n.title.endswith("on collector1"))
        self.assertIn("Add it as a volume in the studio after the import.", warning.detail)
        self.assertEqual(result.volumes, [])
        lab = self.create(result)
        self.assertFalse(NodeVolume.objects.filter(lab=lab).exists())
        self.assertTrue(OrphanVolume.objects.filter(host=self.host).exists())

    def test_generated_name_skips_an_adopted_one(self) -> None:
        """A name generated later never meets an adopted ``netstudio-<lab>-<id>``."""
        lab = make_lab(self.user, self.host, "later")
        node = make_node(lab, make_app_template(), "grafana")
        first = NodeVolume.objects.create(node=node, name="a", path="/a")
        # The next row takes the id after ``first``: adopt the name it would be given.
        NodeVolume.objects.create(
            node=node, name="adopted", path="/b", docker_name=f"netstudio-{lab.pk}-{first.pk + 2}"
        )
        third = NodeVolume.objects.create(node=node, name="c", path="/c")
        self.assertEqual(third.pk, first.pk + 2)
        self.assertEqual(third.docker_name, f"netstudio-{lab.pk}-{third.pk}-2")
        # An orphan of the host with the candidate name is avoided too.
        fourth_pk = third.pk + 1
        OrphanVolume.objects.create(
            host=self.host, name=f"netstudio-{lab.pk}-{fourth_pk}", seen_at=self.seen
        )
        fourth = NodeVolume.objects.create(node=node, name="d", path="/d")
        self.assertEqual(fourth.docker_name, f"netstudio-{lab.pk}-{fourth.pk}-2")


class ManageDialogTests(TestCase):
    """The dialog shows each volume, and Manage creates the volumes it showed."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host with a lab started by hand, one orphan volume and an app template."""
        cls.user = make_user("lu", Role.LAB_USER)
        cls.host = make_host("hand-host", mgmt_pool="172.22.0.0/16")
        enroll(cls.host)
        make_app_template()
        OrphanVolume.objects.create(
            host=cls.host,
            name="netstudio-17-18",
            lab_id=17,
            size_bytes=5_000_000,
            seen_at=timezone.now(),
        )
        cls.hand_run = UnmanagedLab.objects.create(
            host=cls.host,
            name="jeje",
            nodes=[{"name": "collector1", "container": "clab-jeje-collector1", "state": "running"}],
            network="clab-jeje",
            subnet="172.31.0.0/24",
            topology_file="/opt/jeje.clab.yml",
            topology_nodes=["collector1"],
            seen_at=timezone.now(),
        )
        cls.url = f"/hosts/{cls.host.pk}/unmanaged/jeje/manage"

    def setUp(self) -> None:
        """Sign in as the lab user."""
        self.client.force_login(self.user)

    def test_dialog_lists_the_volumes(self) -> None:
        """Data kept with its size, new with the reason, and the corrected callout."""
        text = (
            "name: jeje\ntopology:\n  nodes:\n    collector1:\n      kind: linux\n"
            "      volumes:\n        - netstudio-17-18:/app/storage\n"
            "        - missing-volume:/other\n"
        )
        self.client.get(self.url, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.UNMANAGED_READ)
        run_read(operation, {"topology_file": "/opt/jeje.clab.yml", "topology": text})
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(response, 'id="manage-volumes"')
        self.assertContains(response, "Data kept")
        self.assertContains(response, "4.8")  # 5 000 000 bytes
        self.assertContains(response, "New (empty)")
        self.assertContains(response, "absent from the host")
        self.assertContains(response, "Deleting the new lab deletes its volumes")
        self.assertContains(response, "The lab started by hand keeps running")
        self.assertContains(response, "Stop the old lab before the first start")
        self.assertContains(response, "Manage and restart")

        # Manage creates what the dialog showed.
        proposal = build_proposal(self.hand_run, read_host_topology(operation.jobs.get().result))
        lab, _ = manage(proposal, "jeje", {}, str(proposal.subnet), self.user)
        adopted = NodeVolume.objects.get(lab=lab, path="/app/storage")
        self.assertEqual((adopted.docker_name, adopted.size_bytes), ("netstudio-17-18", 5_000_000))
        fresh = NodeVolume.objects.get(lab=lab, path="/other")
        self.assertEqual(fresh.docker_name, f"netstudio-{lab.pk}-{fresh.pk}")
        self.assertFalse(OrphanVolume.objects.filter(host=self.host).exists())
