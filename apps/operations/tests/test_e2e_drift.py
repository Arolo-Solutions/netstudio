"""Fake host scenario of the drift: the daemon inventory moves the lab.

``tests/fakedaemon/lab-drift.yaml`` plays the host of a two-router lab; the test sends the
inventories through the fake daemon, as the daemon does every 5 min: a node exits and the lab
turns degraded, it comes back, a container goes missing while the lab is paused, containers
are left while it is stopped, and a lab created outside NetStudio shows on the host.
Tagged ``e2e``: ``make e2e-fake``.
"""

from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from django.conf import settings
from django.test import override_settings, tag

from apps.hosts.models import UnmanagedLab
from apps.labs.models import Lab
from apps.operations.models import Operation
from apps.operations.services import pause_lab, start_lab, stop_lab
from apps.operations.tests import test_e2e_labs

SCENARIO = Path(settings.BASE_DIR) / "tests" / "fakedaemon" / "lab-drift.yaml"


@tag("e2e")
@mock.patch("apps.operations.drift.GRACE", timedelta(0))
class DriftTests(test_e2e_labs.LabLifecycleTests):
    """A node exits: the lab turns degraded, and the other drifts."""

    scenario = SCENARIO
    #: The lifecycle scenario of the parent class does not run here.
    test_lifecycle = None

    def send_inventory(self, nodes: dict[str, str], *, unmanaged: bool = False) -> None:
        """Send an inventory listing the lab containers ``nodes`` (name: Docker state)."""
        lab = {
            "name": self.lab.name,
            "netstudio_lab_id": self.lab.pk,
            "nodes": sorted(nodes),
            "network": f"lab-{self.lab.name}",
            "subnet": self.lab.mgmt_subnet,
        }
        containers: list[dict[str, Any]] = [
            {
                "id": f"c-{node}",
                "name": f"clab-{self.lab.name}-{node}",
                "state": state,
                "lab": self.lab.name,
                "node": node,
            }
            for node, state in nodes.items()
        ]
        labs = [lab] if nodes else []
        if unmanaged:
            labs.append(
                {
                    "name": "scratch",
                    "netstudio_lab_id": None,
                    "nodes": ["srl1"],
                    "network": "clab",
                    "subnet": "172.20.20.0/24",
                }
            )
            containers.append(
                {"id": "x1", "name": "clab-scratch-srl1", "state": "running", "lab": "scratch"}
            )
        self.daemon.step_inventory(
            images=[], labs=labs, containers=containers, volumes=[], ports=[]
        )
        self.lab.refresh_from_db()

    def last_refresh(self) -> Operation:
        """Return the last state refresh of the lab."""
        return Operation.objects.filter(lab=self.lab, kind=Operation.Kind.STATE_REFRESH).latest(
            "id"
        )

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1")
    def test_drift(self) -> None:
        """Node exits, comes back; missing while paused; left while stopped; unmanaged lab."""
        lab = self.finish(start_lab(self.lab, self.user))
        self.assertEqual(lab.state, Lab.State.RUNNING)

        # A node exits: the next inventory makes the lab degraded.
        self.send_inventory({"spine1": "running", "leaf1": "exited"}, unmanaged=True)
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)
        self.assertEqual(self.states(), {"leaf1": "exited", "spine1": "running"})
        refresh = self.last_refresh()
        self.assertEqual(refresh.summary, "leaf1 exited, lab degraded")
        self.assertIsNone(refresh.user)
        unmanaged = UnmanagedLab.objects.get(host=self.host)
        self.assertEqual((unmanaged.name, unmanaged.subnet), ("scratch", "172.20.20.0/24"))

        # Started again by hand on the host: running.
        self.send_inventory({"spine1": "running", "leaf1": "running"})
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertEqual(self.last_refresh().summary, "every node running, lab running")
        self.assertFalse(UnmanagedLab.objects.exists())

        # Paused, then a container is removed by hand: degraded.
        lab = self.finish(pause_lab(self.lab, self.user))
        self.assertEqual(lab.state, Lab.State.PAUSED)
        self.send_inventory({"spine1": "exited", "leaf1": "exited"})
        self.assertEqual(self.lab.state, Lab.State.PAUSED)
        self.send_inventory({"spine1": "exited"})
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)
        self.assertEqual(
            self.last_refresh().summary,
            "containers missing while the lab is paused: leaf1, lab degraded",
        )

        # Stop (destroy) cleans up; containers found afterwards make it degraded again.
        lab = self.finish(stop_lab(self.lab, self.user))
        self.assertEqual(lab.state, Lab.State.STOPPED)
        self.send_inventory({})
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.send_inventory({"spine1": "running"})
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)
        lab = self.finish(stop_lab(self.lab, self.user))
        self.assertEqual(lab.state, Lab.State.STOPPED)
        self.assertEqual(
            Operation.objects.filter(lab=self.lab, kind=Operation.Kind.STATE_REFRESH).count(), 4
        )
