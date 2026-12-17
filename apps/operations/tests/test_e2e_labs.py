"""Fake host scenario of the lab lifecycle: one step per action.

NetStudio is served over HTTP and ``tests/fakedaemon/lab-lifecycle.yaml`` plays its host: start
(degraded), restart a node, pause, resume, stop, start again, force stop with the cleanup, a
start that fails on the host, and a stop of the failed lab. Tagged ``e2e``: ``make e2e-fake``.
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from django.conf import settings
from django.contrib.auth.models import Group
from django.test import LiveServerTestCase, override_settings, tag

from apps.accounts.roles import Role
from apps.daemonapi.tests.fakedaemon import FakeDaemon, load_scenario
from apps.hosts.models import Host
from apps.hosts.services import create_host, revoke_daemon
from apps.labs.models import Lab
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_lab, make_user
from apps.labs.tests.topology_data import make_templates, two_routers
from apps.operations.models import Operation
from apps.operations.services import (
    LabBusy,
    force_stop_lab,
    pause_lab,
    restart_node,
    resume_lab,
    start_lab,
    stop_lab,
)

SCENARIO = Path(settings.BASE_DIR) / "tests" / "fakedaemon" / "lab-lifecycle.yaml"
#: Longest wait for each thing the scenario waits for, in seconds.
TIMEOUT = 20


class FakeHostTestCase(LiveServerTestCase):
    """A host played by the fake daemon of ``SCENARIO`` and a two-router lab on it."""

    #: Scenario the fake daemon plays.
    scenario = SCENARIO

    def setUp(self) -> None:
        """A host whose fake daemon runs in a thread, and a two-router lab on it."""
        self.host = Host(
            name="fake-host-1",
            address="fake-host-1.example.com",
            port_range_start=20000,
            port_range_end=29999,
            mgmt_pool="172.20.0.0/16",
        )
        token = create_host(self.host)
        # An earlier live server test flushes the role groups of the data migration.
        for role in Role:
            Group.objects.get_or_create(name=role)
        make_templates()
        self.user = make_user("alice")
        self.lab = make_lab(self.user, self.host)
        save_topology(self.lab, two_routers(), self.user, None)

        self.errors: list[BaseException] = []
        client = httpx.Client(base_url=self.live_server_url, timeout=60)
        self.addCleanup(client.close)
        self.daemon = daemon = FakeDaemon(
            client, load_scenario(self.scenario), token=token, fixed_interval=1
        )

        def run() -> None:
            try:
                daemon.run()
            except BaseException as exc:  # reported by the test thread
                self.errors.append(exc)

        self.thread = threading.Thread(target=run, name="fakedaemon", daemon=True)
        self.thread.start()
        self.wait_for(lambda: self.host_status() == Host.Status.ONLINE, "the host online")

    def tearDown(self) -> None:
        """Revoke the daemon: the fake daemon stops."""
        revoke_daemon(self.host)
        self.thread.join(TIMEOUT)

    # Helpers.

    def wait_for(self, check: Callable[[], bool], what: str) -> None:
        """Call ``check`` until it is true; fail after ``TIMEOUT`` s or on a daemon error."""
        deadline = time.monotonic() + TIMEOUT
        while not check():
            self.assertFalse(self.errors, self.errors)
            if time.monotonic() > deadline:
                raise AssertionError(f"Timed out waiting for {what}")
            time.sleep(0.2)
        self.assertFalse(self.errors, self.errors)

    def host_status(self) -> str:
        """Return the stored status of the host."""
        return Host.objects.get(pk=self.host.pk).status

    def finish(self, operation: Operation, status: str = Operation.Status.SUCCEEDED) -> Lab:
        """Wait for the end of ``operation``, check its status, return the lab reloaded."""

        def ended() -> bool:
            operation.refresh_from_db()
            return operation.status not in Operation.ACTIVE_STATUSES

        self.wait_for(ended, f"the end of {operation}")
        self.assertEqual(operation.status, status, operation.log)
        self.lab.refresh_from_db()
        return self.lab

    def states(self) -> dict[str, str]:
        """Return the runtime state of each node."""
        return dict(self.lab.nodes.values_list("name", "runtime_state"))


@tag("e2e")
class LabLifecycleTests(FakeHostTestCase):
    """Every lab lifecycle action against a fake host."""

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1")
    def test_lifecycle(self) -> None:
        """Start, restart, pause, resume, stop, start, force stop, failed start, stop."""
        # Start: leaf1 crashed at boot, the lab is degraded.
        operation = start_lab(self.lab, self.user)
        self.assertEqual(self.lab.state, Lab.State.DEPLOYING)
        lab = self.finish(operation)
        self.assertEqual(lab.state, Lab.State.DEGRADED)
        self.assertEqual(lab.mgmt_subnet, "172.20.0.0/24")
        self.assertEqual(self.states(), {"leaf1": "exited", "spine1": "running"})
        self.assertIn("containerlab deploy dc-fabric", operation.log)
        self.assertIn("Nodes not running: leaf1.", operation.log)

        # Restart leaf1: running again. A second request meanwhile is busy.
        leaf = lab.nodes.get(name="leaf1")
        operation = restart_node(lab, leaf, self.user)
        with self.assertRaises(LabBusy):
            restart_node(lab, leaf, self.user)
        lab = self.finish(operation)
        self.assertEqual(lab.state, Lab.State.RUNNING)
        self.assertIn("restart leaf1 of dc-fabric", operation.log)

        # Pause, then resume.
        lab = self.finish(pause_lab(lab, self.user))
        self.assertEqual(lab.state, Lab.State.PAUSED)
        # Docker reports the stopped containers exited: they are paused nodes.
        self.assertEqual(self.states(), {"leaf1": "paused", "spine1": "paused"})
        lab = self.finish(resume_lab(lab, self.user))
        self.assertEqual(lab.state, Lab.State.RUNNING)
        self.assertEqual(self.states(), {"leaf1": "running", "spine1": "running"})

        # Stop (destroy), then start again with the same subnet and addresses.
        addresses = dict(lab.nodes.values_list("name", "mgmt_ipv4"))
        lab = self.finish(stop_lab(lab, self.user))
        self.assertEqual(lab.state, Lab.State.STOPPED)
        self.assertEqual(set(self.states().values()), {"unknown"})
        lab = self.finish(start_lab(lab, self.user))
        self.assertEqual(lab.state, Lab.State.RUNNING)
        self.assertEqual(dict(lab.nodes.values_list("name", "mgmt_ipv4")), addresses)

        # Force stop: stopped at once, the daemon cleans up.
        operation = force_stop_lab(lab, self.user)
        self.assertEqual(lab.state, Lab.State.STOPPED)
        self.assertTrue(lab.cleanup_pending)
        lab = self.finish(operation)
        self.assertFalse(lab.cleanup_pending)
        self.assertIn("containerlab destroy dc-fabric", operation.log)

        # A start that fails on the host: the lab is failed, the log tells why.
        operation = start_lab(lab, self.user)
        lab = self.finish(operation, Operation.Status.FAILED)
        self.assertEqual(lab.state, Lab.State.FAILED)
        self.assertIn("host port already in use", operation.summary)

        # The failed lab is stopped (destroy).
        lab = self.finish(stop_lab(lab, self.user))
        self.assertEqual(lab.state, Lab.State.STOPPED)
