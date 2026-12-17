"""Node readiness: Docker health and SSH probe."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.catalog.tests.helpers import make_template
from apps.daemonapi.services.inventory import receive_inventory
from apps.daemonapi.tests.helpers import post
from apps.hosts.tests.helpers import enroll
from apps.labs.models import Lab, Node
from apps.labs.services.readiness import (
    Reported,
    apply_host_readiness,
    apply_readiness,
    ready_summary,
    set_readiness,
)
from apps.labs.tests.helpers import make_app_template, make_host, make_lab, make_node, make_user
from apps.operations.lab_results import apply_nodes
from apps.operations.models import Operation
from apps.operations.tests.test_drift import container, inventory

RUNNING = Node.RuntimeState.RUNNING


class ReadinessTestCase(TestCase):
    """A running lab of two routers and an app."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Host, lab, nodes r1, r2 (routers) and web (app)."""
        cls.host = make_host()
        cls.user = make_user("alice")
        cls.lab = make_lab(cls.user, cls.host, state=Lab.State.RUNNING, mgmt_subnet="172.20.0.0/24")
        router = make_template("SR Linux")
        make_node(cls.lab, router, "r1", runtime_state=RUNNING)
        make_node(cls.lab, router, "r2", runtime_state=RUNNING)
        make_node(cls.lab, make_app_template(), "web", runtime_state=RUNNING)

    def node(self, name: str) -> Node:
        """Return the node ``name`` reloaded."""
        return Node.objects.select_related("template").get(lab=self.lab, name=name)


class SetReadinessTests(ReadinessTestCase):
    """``set_readiness`` on one node."""

    def test_health_since_moves_on_change_only(self) -> None:
        node = self.node("r1")
        t0 = timezone.now()
        self.assertEqual(
            set_readiness(node, running=True, now=t0, health="starting"),
            ["health", "health_since"],
        )
        self.assertEqual(set_readiness(node, running=True, now=t0 + timedelta(minutes=1)), [])
        set_readiness(node, running=True, now=t0 + timedelta(minutes=1), health="starting")
        self.assertEqual(node.health_since, t0)
        set_readiness(node, running=True, now=t0 + timedelta(minutes=2), health="healthy")
        self.assertEqual((node.health, node.health_since), ("healthy", t0 + timedelta(minutes=2)))
        set_readiness(node, running=True, now=t0, health="bogus")
        self.assertEqual((node.health, node.health_since), ("", None))

    def test_ssh_and_stop(self) -> None:
        node = self.node("r1")
        now = timezone.now()
        set_readiness(node, running=True, now=now, health="healthy", ssh_ready=True)
        self.assertEqual((node.ssh_ready, node.ssh_checked_at), (True, now))
        set_readiness(node, running=True, now=now, ssh_ready=None)
        self.assertEqual((node.ssh_ready, node.ssh_checked_at), (None, None))
        set_readiness(node, running=True, now=now, health="starting", ssh_ready=False)
        set_readiness(node, running=False, now=now)
        self.assertEqual(
            (node.health, node.health_since, node.ssh_ready, node.ssh_checked_at),
            ("", None, None, None),
        )


class NodeReadinessTests(ReadinessTestCase):
    """Booting, SSH and Ready of a node."""

    def test_states(self) -> None:
        r1 = self.node("r1")
        self.assertTrue(r1.is_ready)
        r1.health = Node.Health.STARTING
        self.assertTrue(r1.is_booting)
        self.assertFalse(r1.is_ready)
        r1.health = Node.Health.UNHEALTHY
        self.assertTrue(r1.is_booting)
        r1.health = Node.Health.HEALTHY
        r1.ssh_ready = False
        self.assertFalse(r1.is_booting)
        self.assertTrue(r1.ssh_waiting)
        self.assertFalse(r1.is_ready)
        r1.ssh_ready = True
        self.assertTrue(r1.is_ready)
        r1.runtime_state = Node.RuntimeState.EXITED
        r1.health = Node.Health.STARTING
        self.assertFalse(r1.is_booting)
        self.assertFalse(r1.is_ready)

    def test_app_without_ssh_is_ready(self) -> None:
        web = self.node("web")
        web.ssh_ready = False
        self.assertFalse(web.ssh_waiting)
        self.assertTrue(web.is_ready)
        web.health = Node.Health.STARTING
        self.assertFalse(web.is_ready)

    def test_ready_summary(self) -> None:
        self.assertIsNone(ready_summary(self.lab))
        Node.objects.filter(lab=self.lab, name="r2").update(health="starting")
        Node.objects.filter(lab=self.lab, name="r1").update(ssh_ready=False)
        self.assertEqual(ready_summary(self.lab), {"ready": 1, "total": 3, "waiting": ["r1", "r2"]})
        self.lab.state = Lab.State.DEPLOYING
        self.assertIsNone(ready_summary(self.lab))


class InventoryReadinessTests(ReadinessTestCase):
    """Health and SSH from the inventory (drift consumer)."""

    def send(self, *containers: dict) -> None:
        """Receive an inventory with ``containers`` for the lab."""
        receive_inventory(self.host, inventory(("dc-fabric", self.lab.pk, list(containers))))

    def test_stored_and_cleared(self) -> None:
        r1 = {**container("dc-fabric", "r1"), "health": "starting", "ssh_ready": False}
        r2 = {**container("dc-fabric", "r2"), "health": "healthy", "ssh_ready": True}
        web = container("dc-fabric", "web")
        self.send(r1, r2, web)
        node = self.node("r1")
        self.assertEqual((node.health, node.ssh_ready), ("starting", False))
        self.assertIsNotNone(node.health_since)
        self.assertIsNotNone(node.ssh_checked_at)
        self.assertTrue(node.is_booting)
        self.assertTrue(self.node("r2").is_ready)
        self.assertEqual((self.node("web").health, self.node("web").ssh_ready), ("", None))
        since = node.health_since
        self.send(r1, r2, web)
        self.assertEqual(self.node("r1").health_since, since)
        # r1 exits, r2 has no container any more: their readiness goes.
        self.send({**container("dc-fabric", "r1", "exited"), "health": "starting"}, web)
        for name in ("r1", "r2"):
            node = self.node(name)
            self.assertEqual((node.health, node.ssh_ready, node.health_since), ("", None, None))

    def test_stored_while_an_operation_holds_the_lab(self) -> None:
        """A start in progress: the drift leaves the lab alone, the readiness is stored."""
        Operation.objects.create(kind=Operation.Kind.LAB_START, lab=self.lab, host=self.host)
        self.send({**container("dc-fabric", "r1"), "health": "starting", "ssh_ready": False})
        self.assertTrue(self.node("r1").is_booting)

    def test_older_daemon(self) -> None:
        """No health and no ssh_ready: nothing to show, every running node is ready."""
        self.send(*(container("dc-fabric", n) for n in ("r1", "r2", "web")))
        self.assertIsNone(ready_summary(self.lab))


class ReadinessReportTests(ReadinessTestCase):
    """``POST /daemon/v1/readiness``."""

    def setUp(self) -> None:
        """Enroll the host."""
        enroll(self.host)

    def body(self, **extra) -> dict:
        """Return a report with r1 booting and r2 ready."""
        return {
            "containers": [
                {"id": "a", "lab": "dc-fabric", "node": "r1", "state": "running",
                 "health": "unhealthy", "ssh_ready": False, **extra},
                {"id": "b", "lab": "dc-fabric", "node": "r2", "state": "running",
                 "ssh_ready": True, **extra},
            ]
        }  # fmt: skip

    def test_stored(self) -> None:
        response = post(self.client, "readiness", self.body(lab_id=self.lab.pk), host=self.host)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(self.node("r1").is_booting)
        self.assertTrue(self.node("r2").ssh_ready)

    def test_lab_by_name_and_other_labs(self) -> None:
        """Without a lab id the lab is found by name; another lab's containers are ignored."""
        post(self.client, "readiness", self.body(), host=self.host)
        self.assertEqual(self.node("r1").health, "unhealthy")
        other = self.body(lab_id=self.lab.pk + 100)
        other["containers"][0]["health"] = "healthy"
        post(self.client, "readiness", other, host=self.host)
        self.assertEqual(self.node("r1").health, "unhealthy")

    def test_nodes_not_listed_are_kept(self) -> None:
        Node.objects.filter(lab=self.lab, name="web").update(ssh_ready=True)
        post(self.client, "readiness", self.body(lab_id=self.lab.pk), host=self.host)
        self.assertTrue(self.node("web").ssh_ready)

    def test_refused(self) -> None:
        self.assertEqual(post(self.client, "readiness", self.body()).status_code, 401)
        bad = post(self.client, "readiness", {"containers": [{"lab": "x"}]}, host=self.host)
        self.assertEqual(bad.status_code, 400)
        bad = post(
            self.client, "readiness", self.body(ssh_ready="yes", lab_id=self.lab.pk), host=self.host
        )
        self.assertEqual(bad.status_code, 400)

    def test_draft_lab_ignored(self) -> None:
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DRAFT)
        items = [("dc-fabric", None, Reported("r1", "running", "starting", False))]
        self.assertEqual(apply_host_readiness(self.host, items), 0)


class JobResultReadinessTests(ReadinessTestCase):
    """Health in the node results of the lab jobs."""

    def test_inspect_result(self) -> None:
        reported = [
            {"name": "r1", "state": "running", "container_id": "c1", "health": "starting"},
            {"name": "r2", "state": "exited", "container_id": "c2", "health": "starting"},
        ]
        apply_readiness(self.lab, [Reported("r2", "running", "", True)], missing_cleared=False)
        apply_nodes(self.lab, reported, missing_gone=True)
        self.assertEqual(self.node("r1").health, "starting")
        r2 = self.node("r2")
        self.assertEqual((r2.health, r2.ssh_ready), ("", None))
        self.assertEqual(self.node("web").runtime_state, Node.RuntimeState.UNKNOWN)


class ServicePortsTests(ReadinessTestCase):
    """The TCP check of the management services: stored, cleared, shown."""

    def setUp(self) -> None:
        """Enroll the host; r1 forwards SSH and gNMI (services of its template) and SNMP."""
        from apps.labs.models import PortForward

        enroll(self.host)
        r1 = self.node("r1")
        template = r1.template
        template.services.all().delete()
        template.services.create(service="ssh", port=22)
        template.services.create(service="gnmi", port=57400)
        template.services.create(service="snmp", port=161, protocol="udp")
        template.services.create(service="netconf", port=830)
        for number, (port, protocol) in enumerate(((22, "tcp"), (57400, "tcp"), (161, "udp"))):
            PortForward.objects.create(
                lab=self.lab, node=r1, node_port=port, protocol=protocol, host_port=20100 + number
            )

    def report(self, ports) -> int:
        """Post a readiness report of r1 with ``service_ports``; return the status."""
        item = {"id": "a", "lab": "dc-fabric", "lab_id": self.lab.pk, "node": "r1"}
        item.update(state="running", ssh_ready=True, service_ports=ports)
        body = {"containers": [item]}
        return post(self.client, "readiness", body, host=self.host).status_code

    def test_stored_shown_and_cleared(self) -> None:
        """Stored from the report; each forwarded service gets its state (NETCONF is not
        forwarded, SNMP is UDP, SSH is the SSH column); a stop clears it."""
        self.assertEqual(self.report({"22/tcp": True, "57400/tcp": False}), 202)
        r1 = self.node("r1")
        self.assertEqual(r1.service_ports, {"22/tcp": True, "57400/tcp": False})
        self.assertEqual(
            [(s["label"], s["state"]) for s in r1.service_states()],
            [("SNMP", "unchecked"), ("gNMI", "down")],
        )
        set_readiness(r1, running=False, now=timezone.now())
        self.assertEqual(r1.service_ports, {})

    def test_snmp_checked(self) -> None:
        """SNMP answered a GET of sysDescr: green, no longer unchecked."""
        self.assertEqual(self.report({"161/udp": True, "57400/tcp": True}), 202)
        self.assertEqual(
            [(s["label"], s["state"]) for s in self.node("r1").service_states()],
            [("SNMP", "ok"), ("gNMI", "ok")],
        )
        self.assertEqual(self.report({"161/udp": False}), 202)
        self.assertIn(
            ("SNMP", "down"), [(s["label"], s["state"]) for s in self.node("r1").service_states()]
        )

    def test_bad_ports_refused(self) -> None:
        """A key that is not ``<port>/tcp`` or ``161/udp`` (SNMP), or a value that is not a
        boolean, is a 400."""
        self.assertEqual(self.report({"53/udp": True}), 400)
        self.assertEqual(self.report({"22/tcp": "yes"}), 400)
        self.assertEqual(self.report(["22/tcp"]), 400)

    def test_report_without_the_check_clears_it(self) -> None:
        """A report without ``service_ports`` (an older daemon, a node no longer probed)
        leaves no stale check behind."""
        self.report({"22/tcp": True})
        items = [("dc-fabric", self.lab.pk, Reported("r1", "running", "", True))]
        apply_host_readiness(self.host, items)
        self.assertEqual(self.node("r1").service_ports, {})
