"""Tests of ``manage.py seed_demo``: counts of the demo data, idempotence."""

from io import StringIO

from django.contrib.auth import authenticate
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.accounts.services.roles import get_role, set_role
from apps.catalog.models import Image, Registry, Template
from apps.catalog.services.templates import usage_by_template
from apps.catalog.tests.helpers import drop_shipped
from apps.core.edition import Edition
from apps.hosts.models import Host, HostImage, UnmanagedLab
from apps.labs.models import Lab, LabShare, Link, Node, NodeConfig, NodeVolume, PortForward
from apps.seed.data import DEMO_PASSWORD
from apps.seed.services.demo import counts

#: Row counts of the demo data.
EXPECTED = {
    "users": 6,
    "teams": 3,
    "hosts": 4,
    "registries": 4,
    "build sources": 1,
    # The 8 base demo images and FortiGate 7.6.7 built from vrnetlab.
    "images": 9,
    # The 8 base demo templates, plus the shipped n9kv, c8000v, OcNOS, RouterOS and Ubuntu VM
    # (catalog 0004) the seed leaves.
    "templates": 13,
    "labs": 7,
    "nodes": 50,
    "links": 50,
    "port forwards": 10,
    "volumes": 5,
    "lab shares": 6,
    "configurations": 23,
    "unmanaged labs": 1,
}

#: Lab list of the demo data: state, host, owner and node count.
LABS = {
    "evpn-fabric": ("running", "lab-host-1", "alice", 8),
    "bgp-peering": ("paused", "lab-host-1", "bob", 6),
    "collector-e2e": ("degraded", "lab-host-1", "alice", 11),
    "fw-policy": ("deploying", "lab-host-2", "sarah", 5),
    "segment-routing": ("stopped", "lab-host-2", "bob", 7),
    "te-demo": ("failed", "lab-host-1", "alice", 9),
    "ospf-basics": ("draft", "lab-host-2", "sarah", 4),
}

#: The "used" column of the Templates page: labs per template.
TEMPLATE_LABS = {
    "srlinux": 4,
    "ceos": 3,
    "xrd": 1,
    "crpd": 0,
    "fortigate": 2,
    "panos": 1,
    "linux": 6,
    "nginx": 2,
}


def seed() -> str:
    """Run the command with DEBUG on and return its output."""
    out = StringIO()
    with override_settings(DEBUG=True):
        call_command("seed_demo", stdout=out)
    return out.getvalue()


class SeedRefusedTests(TestCase):
    """Known passwords never reach a production database."""

    def test_refused_without_debug(self):
        """Without DEBUG the command fails and writes nothing."""
        with override_settings(DEBUG=False), self.assertRaisesMessage(CommandError, "DEBUG"):
            call_command("seed_demo", stdout=StringIO())
        self.assertFalse(Host.objects.exists())
        self.assertFalse(User.objects.exists())


@override_settings(EDITION=Edition(max_hosts=1))
class SeedOneHostTests(TestCase):
    """The demo data in Core."""

    def test_one_host_with_every_lab(self):
        """Same data on lab-host-1 alone, with the images its labs need; idempotent."""
        for _run in range(2):
            seed()
            self.assertEqual(counts(), EXPECTED | {"hosts": 1})
        host = Host.objects.get()
        self.assertEqual((host.name, host.status), ("lab-host-1", "online"))
        states = dict(Lab.objects.values_list("name", "state"))
        self.assertEqual(states, {name: lab[0] for name, lab in LABS.items()})
        subnets = list(Lab.objects.exclude(mgmt_subnet="").values_list("mgmt_subnet", flat=True))
        self.assertEqual(len(subnets), len(set(subnets)))
        self.assertTrue(HostImage.objects.filter(image__reference__contains="paloalto").exists())

    def test_labs_of_an_older_seed_stay(self):
        """A database seeded with every demo host gets no second copy of a lab."""
        with override_settings(EDITION=Edition(max_hosts=None)):
            seed()
        seed()
        self.assertEqual(counts(), EXPECTED)


@override_settings(EDITION=Edition(max_hosts=None))
class SeedDemoTests(TestCase):
    """One run of the seed on an empty database."""

    @classmethod
    def setUpTestData(cls):
        """Seed once for every test of the class."""
        cls.output = seed()

    def test_counts_match_the_demo_data(self):
        """Each model has the number of rows of the demo data, printed by the command."""
        self.assertEqual(counts(), EXPECTED)
        self.assertIn("nodes: 50", self.output)
        self.assertIn(DEMO_PASSWORD, self.output)

    def test_second_run_changes_nothing(self):
        """Running the command again keeps the counts and the labs."""
        before = list(Lab.objects.values_list("pk", "state", "topology_version"))
        seed()
        self.assertEqual(counts(), EXPECTED)
        self.assertEqual(list(Lab.objects.values_list("pk", "state", "topology_version")), before)

    def test_one_user_per_role_signs_in(self):
        """Every demo user signs in with the demo password; each role has a user."""
        roles = set()
        for user in User.objects.all():
            self.assertEqual(authenticate(username=user.username, password=DEMO_PASSWORD), user)
            roles.add(get_role(user))
        self.assertEqual(roles, set(Role))
        self.assertEqual(get_role(User.objects.get(username="alice")), Role.ADMINISTRATOR)

    def test_hosts(self):
        """Statuses of the host list: two online, one in maintenance, one pending."""
        statuses = dict(Host.objects.values_list("name", "status"))
        self.assertEqual(
            statuses,
            {
                "lab-host-1": "online",
                "lab-host-2": "online",
                "lab-host-3": "maintenance",
                "lab-host-4": "pending",
            },
        )
        host = Host.objects.get(name="lab-host-1")
        self.assertEqual(host.port_range, "20000-29999")
        self.assertEqual(host.host_facts.memory_free_gb, 61)

    def test_registries_and_images(self):
        """Registries with their test result, images with their source and hosts."""
        quay = Registry.objects.get(url="quay.io")
        self.assertFalse(quay.last_test_ok)
        self.assertEqual(quay.auth_summary, "User · alice")
        self.assertEqual(Registry.objects.get(is_default=True).url, "registry-1.docker.io")
        self.assertEqual(Image.objects.live().filter(status="ready").count(), 9)
        self.assertEqual(Image.objects.filter(source=Image.Source.BUILD).count(), 1)
        self.assertEqual(Image.objects.filter(source=Image.Source.UPLOAD).count(), 3)
        multitool = Image.objects.get(reference="ghcr.io/srl-labs/network-multitool:latest")
        self.assertTrue(multitool.update_available)
        self.assertTrue(multitool.short_id.startswith("sha256:77d1be"))
        self.assertEqual(HostImage.objects.filter(image=multitool, present=True).count(), 2)

    def test_templates(self):
        """The templates: crpd disabled, nginx with its default volume, usage per template."""
        templates = {template.slug: template for template in Template.objects.all()}
        self.assertFalse(templates["crpd"].enabled)
        self.assertEqual(templates["nginx"].volumes.get().path, "/usr/share/nginx/html")
        # The measured services of the kind, not SSH alone.
        self.assertEqual(
            [str(service) for service in templates["srlinux"].services.order_by("pk")],
            [
                "SSH 22/tcp",
                "gNMI 57400/tcp",
                "NETCONF 830/tcp",
                "Vendor API 443/tcp",
                "SNMP 161/udp",
            ],
        )
        ceos = templates["ceos"].services.get(service="gnmi")
        self.assertEqual((ceos.port, ceos.enable.endswith("Cli -p 15")), (6030, True))
        self.assertFalse(templates["srlinux"].port_forwards.exists())
        xrd = templates["xrd"]
        self.assertEqual(xrd.interface_name(1), "Gi0-0-0-0")
        self.assertEqual(templates["srlinux"].interface_name(1), "e1-1")
        usages = usage_by_template(templates.values())
        used = {slug: usages[templates[slug].pk].lab_count for slug in TEMPLATE_LABS}
        self.assertEqual(used, TEMPLATE_LABS)

    def test_labs(self):
        """State, host, owner and node count of each lab of the list."""
        for lab in Lab.objects.select_related("host", "owner"):
            state, host, owner, nodes = LABS[lab.name]
            with self.subTest(lab=lab.name):
                self.assertEqual(
                    (lab.state, lab.host.name, lab.owner.username, lab.nodes.count()),
                    (state, host, owner, nodes),
                )
                self.assertEqual(bool(lab.mgmt_subnet), state != "draft")

    def test_deploying_lab_has_its_running_start(self):
        """fw-policy is deploying: its start runs, image transfer done, deploy next (the lab
        operation panel, and "Sarah M. Start fw-policy Running" in the Activity)."""
        from apps.operations.models import Job, Operation
        from apps.operations.services.labs import active_operation

        lab = Lab.objects.get(name="fw-policy")
        operation = active_operation(lab)
        self.assertIsNotNone(operation)
        self.assertEqual(
            (operation.kind, operation.status, operation.user.username),
            (Operation.Kind.LAB_START, Operation.Status.RUNNING, "sarah"),
        )
        self.assertEqual(operation.created_at, lab.last_started_at)
        jobs = list(operation.jobs.order_by("sequence").values_list("type", "status"))
        self.assertEqual(jobs[0], (Job.Type.IMAGES_ENSURE, Job.Status.SUCCEEDED))
        self.assertEqual(jobs[1], (Job.Type.LAB_DEPLOY, Job.Status.QUEUED))
        self.assertIn("deploy: containerlab deploy -t fw-policy.clab.yml", operation.log)
        others = Operation.objects.filter(kind=Operation.Kind.LAB_START).exclude(lab=lab)
        self.assertFalse(others.exists())

    def test_saved_configurations(self):
        """evpn-fabric routers and firewall have the demo image versions; apps none."""
        configs = NodeConfig.objects.filter(node__lab__name="evpn-fabric")
        latest = {}
        for name, version in configs.values_list("node__name", "version"):
            latest[name] = max(version, latest.get(name, 0))
        self.assertEqual(latest, {"spine1": 7, "spine2": 4, "leaf1": 5, "leaf2": 5, "fw1": 2})
        spine1 = {config.version: config for config in configs.filter(node__name="spine1")}
        self.assertEqual(spine1[7].origin, NodeConfig.Origin.MANUAL)
        self.assertTrue(spine1[6].pinned)
        self.assertEqual(spine1[6].comment, "BGP OK")
        self.assertIn("host-name spine1", spine1[7].content)
        self.assertEqual(spine1[7].created_by.username, "alice")
        self.assertEqual(spine1[7].created_at.day, 20)

    def test_unmanaged_lab(self):
        """clab-scratch runs on lab-host-1 outside NetStudio."""
        lab = UnmanagedLab.objects.get()
        self.assertEqual((lab.host.name, lab.name, lab.running), ("lab-host-1", "clab-scratch", 3))
        self.assertEqual(lab.subnet, "172.20.20.0/24")
        subnets = Lab.objects.filter(host=lab.host).values_list("mgmt_subnet", flat=True)
        self.assertNotIn(lab.subnet, subnets)

    def test_evpn_fabric(self):
        """The hand-drawn lab: addresses, links, volumes and pending forwards."""
        lab = Lab.objects.get(name="evpn-fabric")
        self.assertEqual(lab.mgmt_subnet, "172.20.3.0/24")
        nodes = {node.name: node for node in lab.nodes.all()}
        self.assertEqual(nodes["spine1"].mgmt_ipv4, "172.20.3.11")
        self.assertEqual(nodes["app1"].mgmt_mode, Node.MgmtMode.FIXED)
        self.assertFalse(nodes["app3"].mgmt_on)
        self.assertEqual(nodes["leaf2"].runtime_state, Node.RuntimeState.EXITED)
        self.assertEqual(Link.objects.filter(lab=lab).count(), 9)
        self.assertEqual(
            sorted(NodeVolume.objects.filter(lab=lab).values_list("name", flat=True)),
            ["config", "data", "html"],
        )
        statuses = {
            (rule.node.name, rule.node_port): rule.status for rule in lab.port_forwards.all()
        }
        self.assertEqual(statuses[("leaf1", 830)], PortForward.Status.PENDING_REMOVE)
        self.assertEqual(statuses[("app1", 9090)], PortForward.Status.PENDING_ADD)
        self.assertEqual(lab.pending_forward_changes, 2)

    def test_teams_and_shares(self):
        """Teams of the teams page and the labs shared with them."""
        members = {team.name: team.members.count() for team in Team.objects.all()}
        self.assertEqual(members, {"Network team": 4, "Prelude dev": 3, "Trainees": 2})
        share = LabShare.objects.get(team__name="Trainees")
        self.assertEqual((share.lab.name, share.access), ("ospf-basics", "read"))
        thomas = User.objects.get(username="thomas")
        visible = set(Lab.objects.visible_to(thomas).values_list("name", flat=True))
        self.assertEqual(visible, {"evpn-fabric", "bgp-peering", "segment-routing", "ospf-basics"})


@override_settings(EDITION=Edition(max_hosts=None))
class SeedRerunTests(TestCase):
    """A second run restores the demo accounts and leaves edited labs alone."""

    def test_password_and_role_restored(self):
        """A demo user whose password and role changed gets them back."""
        seed()
        user = User.objects.get(username="bob")
        user.set_password("changed")
        user.save()
        set_role(user, Role.VIEWER)
        seed()
        self.assertEqual(authenticate(username="bob", password=DEMO_PASSWORD), user)
        self.assertEqual(get_role(user), Role.LAB_USER)

    def test_existing_lab_left_as_is(self):
        """A lab edited after the seed keeps its edits."""
        seed()
        lab = Lab.objects.get(name="ospf-basics")
        lab.description = "Edited"
        lab.save()
        Node.objects.filter(lab=lab, name="area2-r1").delete()
        seed()
        lab.refresh_from_db()
        self.assertEqual(lab.description, "Edited")
        self.assertEqual(lab.nodes.count(), 3)

    def test_template_made_by_hand_is_reused(self):
        """A template with a demo name but another slug is updated, not duplicated."""
        drop_shipped("Nokia SR Linux")
        Template.objects.create(
            name="Nokia SR Linux",
            slug="nokia-sr-linux",
            category="router",
            vendor="Nokia",
            kind="nokia_srlinux",
            default_image="ghcr.io/nokia/srlinux:25.7.1",
            if_pattern="e1-{n}",
            if_max=8,
            cpu=1,
            memory_mb=1024,
        )
        seed()
        template = Template.objects.get(name="Nokia SR Linux")
        self.assertEqual((template.slug, template.if_max), ("nokia-sr-linux", 32))
        self.assertEqual(Template.objects.count(), EXPECTED["templates"])
        self.assertEqual(usage_by_template([template])[template.pk].lab_count, 4)
