"""The job endpoints: long-poll, claim, log, result, and the ``host.facts`` result."""

from unittest import mock

from django.test import TestCase, override_settings

from apps.daemonapi.tests.helpers import REPORT, get, post
from apps.daemonapi.views import jobs as job_views
from apps.hosts.models import HostCheck
from apps.hosts.tests.helpers import enroll, make_host
from apps.operations.models import Job, Operation
from apps.operations.services import request_host_facts


class LongPollTests(TestCase):
    """``GET /jobs/next?wait=``."""

    def setUp(self) -> None:
        """An enrolled host."""
        self.host = make_host()
        enroll(self.host)

    def test_no_job(self) -> None:
        """``wait=0`` answers 204 at once."""
        response = get(self.client, "jobs/next?wait=0", self.host)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")

    def test_job_ready(self) -> None:
        """A ready job comes back with what the daemon needs."""
        operation = request_host_facts(self.host)
        job = operation.jobs.get()
        response = get(self.client, "jobs/next?wait=0", self.host)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "id": job.pk,
                "type": "host.facts",
                "payload": {},
                "operation_id": operation.pk,
                "sequence": 0,
                "attempt": 0,
                "status": "queued",
            },
        )

    def test_waits_for_a_job(self) -> None:
        """The long-poll looks again until a job arrives, then returns it."""
        host = self.host

        def job_arrives(seconds):
            request_host_facts(host)

        with mock.patch.object(job_views.time, "sleep", side_effect=job_arrives) as sleep:
            response = get(self.client, "jobs/next?wait=25", self.host)
        self.assertEqual(response.status_code, 200)
        sleep.assert_called_once_with(job_views.POLL_INTERVAL)

    def test_waits_until_the_deadline(self) -> None:
        """Without a job, the long-poll answers 204 once ``wait`` seconds have passed."""
        clock = iter([100.0, 100.0, 101.0, 102.5, 103.0])
        with (
            mock.patch.object(job_views.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(job_views.time, "sleep") as sleep,
        ):
            response = get(self.client, "jobs/next?wait=3", self.host)
        self.assertEqual(response.status_code, 204)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 1.0, 0.5])

    def test_default_wait_is_25(self) -> None:
        """No ``wait``: 25 seconds."""
        clock = iter([0.0, 25.0])
        with (
            mock.patch.object(job_views.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(job_views.time, "sleep") as sleep,
        ):
            self.assertEqual(get(self.client, "jobs/next", self.host).status_code, 204)
        sleep.assert_not_called()

    def test_bad_wait(self) -> None:
        """``wait`` outside 0-25 or not a number: 400."""
        for wait in ("-1", "26", "abc"):
            with self.subTest(wait=wait):
                response = get(self.client, f"jobs/next?wait={wait}", self.host)
                self.assertEqual(response.status_code, 400)


class JobCallTests(TestCase):
    """Claim, log and result over HTTP."""

    def setUp(self) -> None:
        """An enrolled host with a queued host.facts job."""
        self.host = make_host()
        enroll(self.host)
        self.operation = request_host_facts(self.host)
        self.job = self.operation.jobs.get()

    def call(self, action: str, body=None, job_id=None):
        """POST ``action`` on the job."""
        return post(self.client, f"jobs/{job_id or self.job.pk}/{action}", body, self.host)

    def test_full_run(self) -> None:
        """Claim, log, result: the facts reach the host and the operation succeeds."""
        response = self.call("claim")
        self.assertEqual((response.status_code, response.json()["status"]), (200, "claimed"))
        self.assertEqual(self.call("log", {"lines": ["hello"]}).status_code, 204)
        facts = {**REPORT["facts"], "kernel": "6.9.1"}
        response = self.call(
            "result", {"status": "succeeded", "result": {**REPORT, "facts": facts}}
        )
        self.assertEqual((response.status_code, response.json()["status"]), (200, "succeeded"))
        self.host.refresh_from_db()
        self.assertEqual(self.host.facts["kernel"], "6.9.1")
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.SUCCEEDED)
        self.assertIn("hello\n", self.operation.log)

    def test_refresh_is_kept_in_the_checks(self) -> None:
        """A requested report is a new check even when nothing changed."""
        self.host.refresh_from_db()
        post(self.client, "heartbeat", REPORT, self.host)
        checks = HostCheck.objects.filter(host=self.host).count()
        self.call("claim")
        self.call("result", {"status": "succeeded", "result": REPORT})
        self.assertEqual(HostCheck.objects.filter(host=self.host).count(), checks + 1)

    def test_failed_job(self) -> None:
        """A failed host.facts job keeps the host facts and fails the operation."""
        self.call("claim")
        response = self.call("result", {"status": "failed", "error": "ErrDocker: no socket"})
        self.assertEqual(response.json()["status"], "failed")
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.summary, "ErrDocker: no socket")

    def test_bad_host_facts_result_fails_the_job(self) -> None:
        """A host.facts result without versions fails the job, the host is untouched."""
        self.call("claim")
        checks = HostCheck.objects.count()
        with self.assertLogs("apps.operations.services.jobs", "ERROR"):
            response = self.call("result", {"status": "succeeded", "result": {"facts": {}}})
        self.assertEqual(response.json()["status"], Job.Status.FAILED)
        self.assertEqual(HostCheck.objects.count(), checks)

    def test_errors(self) -> None:
        """Unknown job 404, wrong state 409, bad body 400."""
        self.assertEqual(self.call("claim", job_id=999999).status_code, 404)
        other = make_host("h2")
        foreign = request_host_facts(other).jobs.get()
        self.assertEqual(self.call("claim", job_id=foreign.pk).status_code, 404)
        self.assertEqual(self.call("log", {"lines": ["x"]}).status_code, 409)
        self.assertEqual(self.call("result", {"status": "succeeded"}).status_code, 409)
        self.call("claim")
        self.assertEqual(self.call("log", {"lines": "x"}).status_code, 400)
        self.assertEqual(self.call("log", {"lines": ["x"] * 1001}).status_code, 400)
        self.assertEqual(self.call("result", {"status": "failed"}).status_code, 400)
        self.assertEqual(self.call("result", {"status": "ok"}).status_code, 400)
        self.assertEqual(
            self.call("result", {"status": "succeeded", "result": []}).status_code, 400
        )

    def test_get_on_a_post_endpoint(self) -> None:
        """Wrong method: 405."""
        self.assertEqual(get(self.client, f"jobs/{self.job.pk}/claim", self.host).status_code, 405)


class ResultSizeTests(TestCase):
    """A job result past ``DATA_UPLOAD_MAX_MEMORY_SIZE`` (a config.save of many nodes)."""

    def setUp(self) -> None:
        """An enrolled host with a claimed host.facts job."""
        self.host = make_host()
        enroll(self.host)
        self.job = request_host_facts(self.host).jobs.get()
        post(self.client, f"jobs/{self.job.pk}/claim", None, self.host)

    def test_a_3_mb_result_is_read(self) -> None:
        """3 MB of result is over Django's 2.5 MB default and still reaches the handler."""
        padding = "x" * (3 * 1024 * 1024)
        response = post(
            self.client,
            f"jobs/{self.job.pk}/result",
            {"status": "succeeded", "result": {**REPORT, "padding": padding}},
            self.host,
        )
        self.assertEqual((response.status_code, response.json()["status"]), (200, "succeeded"))

    @override_settings(DAEMON_RESULT_MAX_BYTES=1024)
    def test_over_the_cap(self) -> None:
        """A result over ``DAEMON_RESULT_MAX_BYTES`` is refused with 400."""
        response = post(
            self.client,
            f"jobs/{self.job.pk}/result",
            {"status": "succeeded", "result": {**REPORT, "padding": "x" * 2048}},
            self.host,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["message"], "The body is too large.")

    def test_other_endpoints_keep_the_default(self) -> None:
        """A 3 MB log call is still refused (Django's default for every other request)."""
        response = post(
            self.client, f"jobs/{self.job.pk}/log", {"lines": ["x" * (3 * 1024 * 1024)]}, self.host
        )
        self.assertEqual(response.status_code, 400)


class LogSequenceTests(TestCase):
    """``seq`` of a log call: a call sent again after a lost answer adds nothing twice."""

    def setUp(self) -> None:
        """An enrolled host with a claimed host.facts job."""
        self.host = make_host()
        enroll(self.host)
        self.operation = request_host_facts(self.host)
        self.job = self.operation.jobs.get()
        post(self.client, f"jobs/{self.job.pk}/claim", None, self.host)

    def log(self, lines, seq=None) -> None:
        """POST ``lines`` with ``seq``; expect 204."""
        body = {"lines": lines} if seq is None else {"lines": lines, "seq": seq}
        response = post(self.client, f"jobs/{self.job.pk}/log", body, self.host)
        self.assertEqual(response.status_code, 204, response.content)

    def lines(self) -> list[str]:
        """The operation log without timestamps, after the claim line."""
        self.operation.refresh_from_db()
        return [line.split(" ", 1)[1] for line in self.operation.log.splitlines()][1:]

    def test_retried_call_is_stored_once(self) -> None:
        """The same batch twice, then one that overlaps: each line once, in order."""
        self.log(["one", "two"], seq=1)
        self.log(["one", "two"], seq=1)
        self.log(["two", "three"], seq=2)
        self.assertEqual(self.lines(), ["one", "two", "three"])

    def test_gap_says_how_many_lines_were_lost(self) -> None:
        """Lines the daemon dropped during an outage: one line says so."""
        self.log(["one"], seq=1)
        self.log(["five"], seq=5)
        self.assertEqual(
            self.lines(), ["one", "(3 log lines lost while NetStudio was unreachable)", "five"]
        )

    def test_without_seq(self) -> None:
        """A daemon that does not number its lines: every call is stored, then numbered on."""
        self.log(["one"])
        self.log(["one"])
        self.log(["three"], seq=3)
        self.assertEqual(self.lines(), ["one", "one", "three"])

    def test_new_claim_starts_again(self) -> None:
        """A job claimed again (attempt 2) numbers its lines from 1."""
        self.log(["one", "two"], seq=1)
        Job.objects.filter(pk=self.job.pk).update(status=Job.Status.QUEUED)
        post(self.client, f"jobs/{self.job.pk}/claim", None, self.host)
        self.log(["again"], seq=1)
        self.assertIn("again", self.lines())

    def test_bad_seq(self) -> None:
        """``seq`` must be a positive integer."""
        for seq in (0, -1, "1", True):
            with self.subTest(seq=seq):
                response = post(
                    self.client, f"jobs/{self.job.pk}/log", {"lines": ["x"], "seq": seq}, self.host
                )
                self.assertEqual(response.status_code, 400)
