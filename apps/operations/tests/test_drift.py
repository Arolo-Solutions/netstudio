"""Drift and unmanaged labs from the daemon inventory."""

from datetime import timedelta
from typing import Any

from django.test import TestCase
from django.utils import timezone

from apps.catalog.tests.helpers import make_template
from apps.daemonapi.payloads import BadPayload
from apps.daemonapi.services.inventory import receive_inventory
from apps.hosts.models import UnmanagedLab
from apps.labs.models import Lab, Node
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.operations.models import Operation

S = Lab.State


def container(lab: str, node: str, state: str = "running") -> dict[str, str]:
    """Return an inventory container of ``node``."""
    return {
        "id": f"c-{node}",
        "name": f"clab-{lab}-{node}",
        "state": state,
        "lab": lab,
        "node": node,
    }


def inventory(*labs: tuple[str, int | None, list[dict[str, str]]], **extra) -> dict[str, Any]:
    """Return an inventory with ``labs`` given as (name, NetStudio lab id, containers)."""
    return {
        "images": [],
        "labs": [
            {
                "name": name,
                "netstudio_lab_id": lab_id,
                "nodes": [c["node"] for c in containers],
                "network": extra.get("network", f"lab-{name}"),
                "subnet": extra.get("subnet", ""),
            }
            for name, lab_id, containers in labs
        ],
        "containers": [c for _, _, containers in labs for c in containers],
        "volumes": [],
        "ports": [],
    }


class DriftTests(TestCase):
    """A two-node lab (spine1, leaf1) checked against what the inventory lists."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host, a lab with two nodes."""
        cls.host = make_host()
        cls.user = make_user("alice")
        template = make_template("SR Linux")
        cls.lab = make_lab(cls.user, cls.host, state=S.RUNNING, mgmt_subnet="172.20.0.0/24")
        make_node(cls.lab, template, "spine1")
        make_node(cls.lab, template, "leaf1")

    def put_in(self, state: str) -> None:
        """Put the lab in ``state`` directly."""
        Lab.objects.filter(pk=self.lab.pk).update(state=state)

    def send(self, *containers: dict[str, str], lab_id: int | None = 0) -> Lab:
        """Receive an inventory listing ``containers`` for the lab; return it reloaded."""
        labs = [("dc-fabric", self.lab.pk if lab_id == 0 else lab_id, list(containers))]
        receive_inventory(self.host, inventory(*labs) if containers else inventory())
        self.lab.refresh_from_db()
        return self.lab

    def states(self) -> dict[str, tuple[str, str]]:
        """Return the runtime state and container id of each node."""
        return {
            name: (state, cid)
            for name, state, cid in self.lab.nodes.values_list(
                "name", "runtime_state", "container_id"
            )
        }

    def refreshes(self) -> list[Operation]:
        """Return the ``state_refresh`` operations of the lab, oldest first."""
        return list(
            Operation.objects.filter(lab=self.lab, kind=Operation.Kind.STATE_REFRESH).order_by("id")
        )

    def test_node_exits_lab_degraded(self) -> None:
        """A running lab whose node exited turns degraded, recorded as a state refresh."""
        lab = self.send(container("dc-fabric", "spine1"), container("dc-fabric", "leaf1", "exited"))
        self.assertEqual(lab.state, S.DEGRADED)
        self.assertEqual(
            self.states(),
            {"spine1": ("running", "c-spine1"), "leaf1": ("exited", "c-leaf1")},
        )
        [refresh] = self.refreshes()
        self.assertEqual(refresh.status, Operation.Status.SUCCEEDED)
        self.assertIsNone(refresh.user)
        self.assertEqual(refresh.host, self.host)
        self.assertEqual(refresh.summary, "leaf1 exited, lab degraded")
        self.assertIn("running -> degraded", refresh.log)

        # The same inventory again changes nothing more.
        self.send(container("dc-fabric", "spine1"), container("dc-fabric", "leaf1", "exited"))
        self.assertEqual(len(self.refreshes()), 1)

    def test_back_to_running(self) -> None:
        """A degraded lab whose nodes all run again is running."""
        self.put_in(S.DEGRADED)
        lab = self.send(container("dc-fabric", "spine1"), container("dc-fabric", "leaf1"))
        self.assertEqual(lab.state, S.RUNNING)
        self.assertEqual(self.refreshes()[0].summary, "every node running, lab running")

    def test_running_lab_missing_from_the_host(self) -> None:
        """No container of a running lab on the host: degraded, nodes without container."""
        lab = self.send()
        self.assertEqual(lab.state, S.DEGRADED)
        self.assertEqual(self.states(), {"spine1": ("unknown", ""), "leaf1": ("unknown", "")})
        self.assertEqual(
            self.refreshes()[0].summary,
            "leaf1 has no container, spine1 has no container, lab degraded",
        )

    def test_running_lab_unchanged(self) -> None:
        """Every node running: no transition, no activity row, runtime fields stored."""
        lab = self.send(container("dc-fabric", "spine1"), container("dc-fabric", "leaf1"))
        self.assertEqual(lab.state, S.RUNNING)
        self.assertEqual(self.refreshes(), [])
        self.assertEqual(self.states()["leaf1"], ("running", "c-leaf1"))

    def test_stopped_lab_with_containers(self) -> None:
        """Containers of a stopped lab found on the host: degraded, so a stop cleans them."""
        self.put_in(S.STOPPED)
        lab = self.send(container("dc-fabric", "spine1"))
        self.assertEqual(lab.state, S.DEGRADED)
        self.assertEqual(
            self.refreshes()[0].summary,
            "containers found while the lab is stopped: spine1, lab degraded",
        )

    def test_stopped_lab_without_containers(self) -> None:
        """A stopped lab with nothing on the host stays stopped."""
        self.put_in(S.STOPPED)
        self.assertEqual(self.send().state, S.STOPPED)
        self.assertEqual(self.refreshes(), [])

    def test_paused_lab(self) -> None:
        """A paused lab with exited containers stays paused; a missing one makes it degraded."""
        self.put_in(S.PAUSED)
        both = (
            container("dc-fabric", "spine1", "exited"),
            container("dc-fabric", "leaf1", "exited"),
        )
        self.assertEqual(self.send(*both).state, S.PAUSED)
        # Exited containers of a paused lab are paused nodes, not crashed ones.
        self.assertEqual(
            self.states(),
            {"spine1": ("paused", "c-spine1"), "leaf1": ("paused", "c-leaf1")},
        )
        lab = self.send(container("dc-fabric", "spine1", "exited"))
        self.assertEqual(lab.state, S.DEGRADED)
        self.assertEqual(
            self.refreshes()[0].summary,
            "containers missing while the lab is paused: leaf1, lab degraded",
        )

    def test_lab_with_an_operation_in_progress_is_skipped(self) -> None:
        """The operation in progress owns the lab state."""
        operation = Operation.objects.create(
            kind=Operation.Kind.LAB_STOP, lab=self.lab, host=self.host
        )
        self.assertEqual(self.send().state, S.RUNNING)
        # Just ended: still skipped, the inventory may predate the last job.
        operation.finish(Operation.Status.SUCCEEDED)
        self.assertEqual(self.send().state, S.RUNNING)
        Operation.objects.filter(pk=operation.pk).update(
            finished_at=timezone.now() - timedelta(minutes=1)
        )
        self.assertEqual(self.send().state, S.DEGRADED)

    def test_git_operation_does_not_skip(self) -> None:
        """A Git operation runs beside lab operations: it does not hold the drift back."""
        Operation.objects.create(kind=Operation.Kind.GIT_PUSH, lab=self.lab, host=self.host)
        self.assertEqual(self.send().state, S.DEGRADED)

    def test_state_refresh_does_not_skip(self) -> None:
        """A Refresh state waits for this inventory: in progress or just ended, it is applied."""
        refresh = Operation.objects.create(
            kind=Operation.Kind.LAB_REFRESH, lab=self.lab, host=self.host
        )
        self.assertEqual(self.send().state, S.DEGRADED)
        Operation.objects.filter(kind=Operation.Kind.STATE_REFRESH).delete()
        refresh.finish(Operation.Status.SUCCEEDED)
        lab = self.send(container("dc-fabric", "spine1"), container("dc-fabric", "leaf1"))
        self.assertEqual(lab.state, S.RUNNING)

    def test_cleanup_pending_is_skipped(self) -> None:
        """A force-stopped lab keeps its containers until the cleanup: not a drift."""
        Lab.objects.filter(pk=self.lab.pk).update(state=S.STOPPED, cleanup_pending=True)
        self.assertEqual(self.send(container("dc-fabric", "spine1")).state, S.STOPPED)

    def test_other_states_are_left_alone(self) -> None:
        """Failed and transient states are not moved by the inventory."""
        for state in (S.FAILED, S.DEPLOYING, S.STOPPING, S.DRAFT):
            self.put_in(state)
            self.assertEqual(self.send().state, state)

    def test_lab_matched_by_name_without_label(self) -> None:
        """A lab listed without NetStudio label but with the name of a lab of the host."""
        lab = self.send(
            container("dc-fabric", "spine1"), container("dc-fabric", "leaf1", "exited"), lab_id=None
        )
        self.assertEqual(lab.state, S.DEGRADED)
        self.assertFalse(UnmanagedLab.objects.exists())

    def test_lab_of_another_host(self) -> None:
        """The inventory of a host never touches the labs of another host."""
        other = make_host("lab-host-2")
        receive_inventory(other, inventory())
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, S.RUNNING)


class UnmanagedLabTests(TestCase):
    """Labs NetStudio did not deploy are listed on the host page."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host."""
        cls.host = make_host()

    def test_rebuilt_on_each_inventory(self) -> None:
        """Found, updated, then dropped when the inventory no longer lists it."""
        scratch = [container("scratch", "srl1"), container("scratch", "client", "exited")]
        receive_inventory(
            self.host,
            inventory(("scratch", None, scratch), network="clab", subnet="172.20.20.0/24"),
        )
        [lab] = UnmanagedLab.objects.filter(host=self.host)
        self.assertEqual(lab.name, "scratch")
        self.assertEqual(lab.network, "clab")
        self.assertEqual(lab.subnet, "172.20.20.0/24")
        self.assertEqual(
            lab.nodes,
            [
                {"name": "client", "container": "clab-scratch-client", "state": "exited"},
                {"name": "srl1", "container": "clab-scratch-srl1", "state": "running"},
            ],
        )
        self.assertEqual(lab.running, 1)
        first_seen = lab.seen_at

        receive_inventory(
            self.host,
            inventory(("scratch", None, [container("scratch", "srl1")]), network="clab"),
        )
        lab.refresh_from_db()
        self.assertEqual(lab.seen_at, first_seen)
        self.assertEqual(len(lab.nodes), 1)

        receive_inventory(self.host, inventory())
        self.assertFalse(UnmanagedLab.objects.exists())

    def test_deleted_netstudio_lab_is_unmanaged(self) -> None:
        """Containers of a lab id NetStudio no longer has on this host are listed."""
        receive_inventory(self.host, inventory(("old", 999, [container("old", "n1")])))
        self.assertEqual(UnmanagedLab.objects.get().name, "old")

    def test_container_without_lab_entry(self) -> None:
        """Containers whose lab is not in ``labs`` still make an unmanaged lab."""
        data = inventory()
        data["containers"] = [container("loose", "n1")]
        receive_inventory(self.host, data)
        self.assertEqual(UnmanagedLab.objects.get().nodes[0]["name"], "n1")

    def test_bad_items(self) -> None:
        """A container without a lab, or a lab id that is not a number, is refused."""
        data = inventory()
        data["containers"] = [{"name": "x"}]
        with self.assertRaises(BadPayload):
            receive_inventory(self.host, data)
        data = inventory(("x", None, []))
        data["labs"][0]["netstudio_lab_id"] = "12"
        with self.assertRaises(BadPayload):
            receive_inventory(self.host, data)


class NodeRuntimeTests(TestCase):
    """The runtime fields keep the Docker states the node model knows."""

    def test_unknown_docker_state(self) -> None:
        """``restarting`` is not a node runtime state: unknown, lab degraded."""
        host = make_host()
        lab = make_lab(make_user("bob"), host, state=S.RUNNING)
        make_node(lab, make_template("SR Linux"), "n1")
        receive_inventory(
            host, inventory(("dc-fabric", lab.pk, [container("dc-fabric", "n1", "restarting")]))
        )
        lab.refresh_from_db()
        self.assertEqual(lab.state, S.DEGRADED)
        self.assertEqual(lab.nodes.get().runtime_state, Node.RuntimeState.UNKNOWN)
        self.assertEqual(
            Operation.objects.get(kind=Operation.Kind.STATE_REFRESH).summary,
            "n1 in an unknown state, lab degraded",
        )
