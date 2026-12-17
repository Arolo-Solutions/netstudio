"""The fake daemon against the real daemon API, in-process through WSGI.

These run in ``make check``; ``test_e2e_fake`` runs it over HTTP against a live server.
"""

from pathlib import Path
from unittest import mock

import httpx
from django.conf import settings
from django.core.handlers.wsgi import WSGIHandler
from django.core.signals import request_finished, request_started
from django.db import close_old_connections
from django.test import TestCase

from apps.daemonapi.tests import fakedaemon
from apps.daemonapi.tests.fakedaemon import (
    DaemonRevoked,
    FakeDaemon,
    ScenarioError,
    fill,
    load_scenario,
    main,
    parse_scenario,
)
from apps.hosts.models import Host
from apps.hosts.services import create_host, revoke_daemon, set_maintenance
from apps.operations.models import Job, Operation
from apps.operations.services import create_operation, request_host_facts

SCENARIOS = Path(settings.BASE_DIR) / "tests" / "fakedaemon"
REPORT = {"daemon_version": "0.2.0", "facts": {"cpu_count": 8, "docker_ok": True}}


def scenario(jobs=None, steps=None, daemon=None):
    """Return a parsed scenario with these blocks."""
    return parse_scenario(
        {"daemon": daemon or REPORT, "jobs": jobs or {}, "steps": steps or ["enroll"]}
    )


class FakeDaemonTestCase(TestCase):
    """Runs the fake daemon through a WSGI transport, inside the test transaction."""

    def setUp(self) -> None:
        """A pending host with its enrollment token; the WSGI client of the daemon."""
        # As django.test.Client does: the handler must not close the test connection.
        request_started.disconnect(close_old_connections)
        request_finished.disconnect(close_old_connections)
        self.addCleanup(request_started.connect, close_old_connections)
        self.addCleanup(request_finished.connect, close_old_connections)
        self.host = Host(
            name="fake-host",
            address="fake-host.example.com",
            port_range_start=20000,
            port_range_end=29999,
            mgmt_pool="172.20.0.0/16",
        )
        self.token = create_host(self.host)
        self.client_http = httpx.Client(
            transport=httpx.WSGITransport(app=WSGIHandler()), base_url="http://testserver"
        )
        self.addCleanup(self.client_http.close)

    def daemon(self, scenario_, enrolled=True) -> FakeDaemon:
        """Return a fake daemon following ``scenario_``, enrolled and polling without waiting."""
        daemon = FakeDaemon(self.client_http, scenario_, token=self.token)
        if enrolled:
            daemon.enroll()
            daemon.heartbeat_interval = 0
        return daemon

    def queue(self, job_type: str, payload=None) -> Job:
        """Queue one job of ``job_type`` for the host."""
        operation = create_operation(
            Operation.Kind.HOST_CHECK, host=self.host, jobs=[(job_type, payload or {})]
        )
        return operation.jobs.get()


class ScenarioFileTests(TestCase):
    """The scenario files and their checks."""

    def test_scenario_files_load(self) -> None:
        """Every scenario of tests/fakedaemon is valid."""
        files = sorted(SCENARIOS.glob("*.yaml"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.name):
                self.assertTrue(load_scenario(path).steps)

    def test_defaults(self) -> None:
        """No daemon block gives the default report; a bare step name is accepted."""
        parsed = parse_scenario({"steps": ["enroll"]})
        self.assertEqual(parsed.report["daemon_version"], "0.1.0")
        self.assertEqual(parsed.steps, [("enroll", {})])

    def test_errors(self) -> None:
        """Malformed scenarios are refused with a message."""
        bad = [
            [],
            {"steps": []},
            {"steps": ["dance"]},
            {"steps": [{"jobs": {"cuont": 1}}]},
            {"steps": [{"enroll": {}, "heartbeat": {}}]},
            {"steps": ["enroll"], "jobs": {"host.facts": {"status": "ok"}}},
            {"steps": ["enroll"], "jobs": {"host.facts": {"reslt": {}}}},
            {"steps": ["enroll"], "jobs": {"host.facts": []}},
            {"steps": ["enroll"], "jobs": {"host.facts": {"log": [{"a": "b"}]}}},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ScenarioError):
                parse_scenario(data)

    def test_fill(self) -> None:
        """Placeholders take payload values; a whole placeholder keeps the type."""
        payload = {"name": "lab1", "nodes": ["r1", "r2"]}
        self.assertEqual(fill("lab ${payload.name}", payload), "lab lab1")
        self.assertEqual(fill({"n": "${payload.nodes}"}, payload), {"n": ["r1", "r2"]})
        self.assertEqual(fill(["${payload.nodes.1}"], payload), ["r2"])
        with self.assertRaises(ScenarioError):
            fill("${payload.missing}", payload)


class HostOnlineTests(FakeDaemonTestCase):
    """Enroll, heartbeat and the host.facts job."""

    def test_enroll_and_heartbeat(self) -> None:
        """The host turns online with the report of the scenario."""
        daemon = self.daemon(scenario(steps=["enroll", {"heartbeat": {}}]), enrolled=False)
        daemon.run()
        self.host.refresh_from_db()
        self.assertEqual(daemon.daemon_id, self.host.pk)
        self.assertEqual(daemon.host_status, "online")
        self.assertEqual(self.host.status, Host.Status.ONLINE)
        self.assertEqual(self.host.daemon_version, "0.2.0")
        self.assertEqual(self.host.facts["cpu_count"], 8)

    def test_heartbeat_expectation(self) -> None:
        """``expect_host_status`` fails when the host is in another status."""
        daemon = self.daemon(scenario(steps=[{"heartbeat": {"expect_host_status": "online"}}]))
        set_maintenance(self.host, True)
        with self.assertRaisesMessage(ScenarioError, "'maintenance'"):
            daemon.run()

    def test_host_facts_job(self) -> None:
        """Refresh: the scripted log and the report as result reach the host."""
        jobs = {"host.facts": {"log": ["reading facts"], "result": "report"}}
        daemon = self.daemon(scenario(jobs=jobs, steps=[{"jobs": {"count": 1, "timeout": 5}}]))
        daemon.scenario.report["facts"] = {"cpu_count": 16, "docker_ok": True}
        operation = request_host_facts(self.host)
        daemon.run()
        operation.refresh_from_db()
        self.host.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertIn("reading facts", operation.log)
        self.assertEqual(self.host.facts["cpu_count"], 16)
        self.assertEqual(daemon.handled, [operation.jobs.get().pk])

    def test_inventory(self) -> None:
        """The inventory step is accepted (202)."""
        daemon = self.daemon(scenario(steps=[{"inventory": {"images": [], "labs": []}}]))
        daemon.run()


class ScriptedAnswerTests(FakeDaemonTestCase):
    """Scripted results: failures, placeholders, order, progress."""

    def test_failed_answer_with_placeholder(self) -> None:
        """A failed answer fails the job with its error, filled from the payload."""
        jobs = {"lab.inspect": {"status": "failed", "error": "no lab ${payload.name}"}}
        daemon = self.daemon(scenario(jobs=jobs, steps=[{"jobs": {"count": 1, "timeout": 5}}]))
        job = self.queue("lab.inspect", {"name": "lab1"})
        daemon.run()
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertEqual(job.error, "no lab lab1")
        self.assertEqual(job.operation.status, Operation.Status.FAILED)

    def test_unscripted_type_fails(self) -> None:
        """A job type with no answer fails, as a daemon that does not know it."""
        daemon = self.daemon(scenario(steps=[{"jobs": {"count": 1, "timeout": 5}}]))
        job = self.queue("lab.destroy", {"name": "lab1"})
        daemon.run()
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertIn("no scripted answer for lab.destroy", job.error)

    def test_answers_in_order_last_repeats(self) -> None:
        """A list of answers is used in order and its last answer repeats."""
        jobs = {
            "lab.inspect": [
                {"status": "failed", "error": "first"},
                {"result": {"lab": "${payload.name}", "attempt": 2}},
            ]
        }
        daemon = self.daemon(scenario(jobs=jobs, steps=[{"jobs": {"count": 1, "timeout": 5}}]))
        statuses = []
        for _ in range(3):
            job = self.queue("lab.inspect", {"name": "lab1"})
            daemon.run()
            job.refresh_from_db()
            statuses.append((job.status, job.result))
        self.assertEqual(statuses[0], (Job.Status.FAILED, {}))
        self.assertEqual(statuses[1], (Job.Status.SUCCEEDED, {"lab": "lab1", "attempt": 2}))
        self.assertEqual(statuses[2], statuses[1])

    def test_progress_in_heartbeat(self) -> None:
        """Progress is sent in a heartbeat while the job runs."""
        jobs = {"lab.deploy": {"progress": [{"step": "${payload.name}", "percent": 50}]}}
        daemon = self.daemon(scenario(jobs=jobs, steps=[{"jobs": {"count": 1, "timeout": 5}}]))
        job = self.queue("lab.deploy", {"name": "lab1"})
        daemon.run()
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.SUCCEEDED)
        self.assertEqual(job.progress, {"step": "lab1", "percent": 50})
        self.assertEqual(daemon.running, {})

    def test_fixed_interval_without_enroll(self) -> None:
        """``--heartbeat`` with ``--daemon-id`` (no enroll step) sets the interval at once."""
        daemon = FakeDaemon(self.client_http, scenario(), daemon_id=1, fixed_interval=2)
        self.assertEqual(daemon.heartbeat_interval, 2)

    def test_log_in_batches(self) -> None:
        """``log_batch`` splits the log into calls of that many lines, 500 ms apart."""
        jobs = {"lab.inspect": {"log": ["one", "two", "three"], "log_batch": 2}}
        daemon = self.daemon(scenario(jobs=jobs, steps=[{"jobs": {"count": 1, "timeout": 5}}]))
        job = self.queue("lab.inspect", {"name": "lab1"})
        calls = []
        send = daemon._call

        def spy(method, path, body=None, **kwargs):
            if path.endswith("/log"):
                calls.append(body["lines"])
            return send(method, path, body, **kwargs)

        with (
            mock.patch.object(daemon, "_call", side_effect=spy),
            mock.patch.object(fakedaemon.time, "sleep") as sleep,
        ):
            daemon.run()
        self.assertEqual(calls, [["one", "two"], ["three"]])
        sleep.assert_any_call(fakedaemon.LOG_BATCH_INTERVAL)
        job.operation.refresh_from_db()
        lines = [line.split(" ", 1)[1] for line in job.operation.log.splitlines()]
        self.assertEqual(lines[1:4], ["one", "two", "three"])

    def test_no_job(self) -> None:
        """``no_job`` passes on an empty queue and fails when a job is waiting."""
        daemon = self.daemon(scenario(steps=[{"no_job": {"wait": 0}}]))
        daemon.run()
        self.queue("host.facts")
        with self.assertRaisesMessage(ScenarioError, "Expected an empty queue"):
            daemon.run()

    def test_jobs_timeout(self) -> None:
        """``jobs`` fails when the jobs do not come in time."""
        daemon = self.daemon(scenario(steps=[{"jobs": {"count": 1, "timeout": 0}}]))
        with self.assertRaisesMessage(ScenarioError, "Only 0 of 1 job(s)"):
            daemon.run()


class RevocationTests(FakeDaemonTestCase):
    """A revoked daemon gets 401 and stops."""

    def test_expect_revoked(self) -> None:
        """``expect_revoked`` passes after a revoke and fails before."""
        daemon = self.daemon(scenario(steps=["expect_revoked"]))
        with self.assertRaisesMessage(ScenarioError, "Expected a 401"):
            daemon.run()
        revoke_daemon(self.host)
        daemon.run()

    def test_serve_stops_when_revoked(self) -> None:
        """``serve`` without a time limit ends at the revocation, like the daemon exits."""
        daemon = self.daemon(scenario(steps=["serve"]))
        revoke_daemon(self.host)
        daemon.run()
        with self.assertRaises(DaemonRevoked):
            daemon.heartbeat()


class CommandLineTests(TestCase):
    """``fakedaemon.py`` as a command."""

    def test_bad_scenario_exits_1(self) -> None:
        """A missing scenario file fails with exit code 1."""
        with self.assertLogs("fakedaemon", "ERROR"):
            code = main(["/nonexistent.yaml", "--server", "http://127.0.0.1:1"])
        self.assertEqual(code, 1)

    def test_unreachable_server_exits_1(self) -> None:
        """A server that does not answer fails with exit code 1."""
        path = str(SCENARIOS / "host-online.yaml")
        with self.assertLogs("fakedaemon", "ERROR"):
            code = main([path, "--server", "http://127.0.0.1:1", "--token", "nse_x"])
        self.assertEqual(code, 1)
