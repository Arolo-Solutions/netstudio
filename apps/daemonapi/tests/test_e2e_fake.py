"""Fake host scenarios: NetStudio served over HTTP, the fake daemon as its host.

Tagged ``e2e``: ``make e2e-fake`` runs them, ``make test`` and ``make check`` leave them out.
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from django.conf import settings
from django.test import LiveServerTestCase, tag

from apps.daemonapi.tests.fakedaemon import FakeDaemon, load_scenario
from apps.hosts.models import Host
from apps.hosts.services import create_host, issue_enrollment_token, revoke_daemon
from apps.operations.models import Operation
from apps.operations.services import request_host_facts

SCENARIOS = Path(settings.BASE_DIR) / "tests" / "fakedaemon"
#: Longest wait for each thing the scenario waits for, in seconds.
TIMEOUT = 20


def wait_for(check: Callable[[], bool], what: str) -> None:
    """Call ``check`` until it is true; fail after ``TIMEOUT`` seconds."""
    deadline = time.monotonic() + TIMEOUT
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {what}")
        time.sleep(0.2)


@tag("e2e")
class HostComesOnlineTests(LiveServerTestCase):
    """``tests/fakedaemon/host-online.yaml``: enrollment, heartbeat and jobs on a fake host."""

    def test_host_comes_online(self) -> None:
        """Add a host, start the daemon with its token, see it online, refresh, revoke."""
        host = Host(
            name="fake-host-1",
            address="fake-host-1.example.com",
            port_range_start=20000,
            port_range_end=29999,
            mgmt_pool="172.20.0.0/16",
        )
        token = create_host(host)
        self.assertEqual(host.status, Host.Status.PENDING)

        errors: list[BaseException] = []
        with httpx.Client(base_url=self.live_server_url, timeout=60) as client:
            daemon = FakeDaemon(
                client,
                load_scenario(SCENARIOS / "host-online.yaml"),
                token=token,
                fixed_interval=1,
            )

            def run() -> None:
                try:
                    daemon.run()
                except BaseException as exc:  # reported by the test thread
                    errors.append(exc)

            thread = threading.Thread(target=run, name="fakedaemon", daemon=True)
            thread.start()

            def status() -> str:
                host.refresh_from_db()
                return host.status

            wait_for(lambda: status() == Host.Status.ONLINE or bool(errors), "the host online")
            self.assertFalse(errors, errors)
            self.assertEqual(host.daemon_version, "0.1.0")
            self.assertEqual(host.facts["kernel"], "6.8.12-4-pve")
            self.assertIsNotNone(host.last_seen_at)

            # An administrator clicks Refresh: the daemon answers host.facts.
            operation = request_host_facts(host)

            def finished() -> bool:
                operation.refresh_from_db()
                return operation.status not in Operation.ACTIVE_STATUSES or bool(errors)

            wait_for(finished, "the host.facts job")
            self.assertFalse(errors, errors)
            self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
            self.assertIn("fakedaemon: reading host facts", operation.log)
            self.assertTrue(host.checks.exists())

            # The administrator revokes the daemon: it gets 401 and stops.
            revoke_daemon(host)
            thread.join(TIMEOUT)
            self.assertFalse(thread.is_alive(), "the fake daemon did not stop after revoke")
            self.assertFalse(errors, errors)
            host.refresh_from_db()
            self.assertEqual(host.status, Host.Status.OFFLINE)


@tag("e2e")
class HostReinstallTests(LiveServerTestCase):
    """Reinstall daemon: a new daemon enrolls the same host."""

    def start(self, client: httpx.Client, token: str, errors: list) -> threading.Thread:
        """Start a fake daemon of ``host-online.yaml`` with ``token`` in a thread."""
        daemon = FakeDaemon(
            client, load_scenario(SCENARIOS / "host-online.yaml"), token=token, fixed_interval=1
        )

        def run() -> None:
            try:
                daemon.run()
            except BaseException as exc:  # reported by the test thread
                errors.append(exc)

        thread = threading.Thread(target=run, name="fakedaemon", daemon=True)
        thread.start()
        return thread

    def refresh(self, host: Host, errors: list) -> Operation:
        """Ask ``host`` for a report and wait for the end of the operation."""
        operation = request_host_facts(host)

        def finished() -> bool:
            operation.refresh_from_db()
            return operation.status not in Operation.ACTIVE_STATUSES or bool(errors)

        wait_for(finished, "the host.facts job")
        self.assertFalse(errors, errors)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        return operation

    def test_reinstall_keeps_the_host(self) -> None:
        """The old daemon works until the new one enrolls, then gets 401; history is kept."""
        host = Host(
            name="fake-host-2",
            address="fake-host-2.example.com",
            port_range_start=20000,
            port_range_end=29999,
            mgmt_pool="172.20.0.0/16",
        )
        token = create_host(host)
        errors: list[BaseException] = []
        with httpx.Client(base_url=self.live_server_url, timeout=60) as client:
            old = self.start(client, token, errors)

            def status() -> str:
                host.refresh_from_db()
                return host.status

            wait_for(lambda: status() == Host.Status.ONLINE or bool(errors), "the host online")
            first = self.refresh(host, errors)
            checks = list(host.checks.values_list("pk", flat=True))

            # Reinstall daemon: a token bound to the host; the old daemon is not cut off yet.
            token, _ = issue_enrollment_token(host)
            self.refresh(host, errors)
            self.assertTrue(old.is_alive())

            new = self.start(client, token, errors)
            old.join(TIMEOUT)
            self.assertFalse(old.is_alive(), "the old daemon did not stop after the reinstall")
            self.assertFalse(errors, errors)
            last = self.refresh(host, errors)
            self.assertIn("claimed by the daemon of fake-host-2", last.log)
            self.assertTrue(new.is_alive())

            host.refresh_from_db()
            self.assertEqual(Host.objects.get().pk, host.pk)
            self.assertEqual(host.status, Host.Status.ONLINE)
            self.assertEqual(Operation.objects.filter(pk=first.pk).count(), 1)
            self.assertTrue(set(checks) <= set(host.checks.values_list("pk", flat=True)))

            revoke_daemon(host)
            new.join(TIMEOUT)
            self.assertFalse(new.is_alive(), "the new daemon did not stop after revoke")
