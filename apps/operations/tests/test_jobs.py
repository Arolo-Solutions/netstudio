"""Operations and the life of their jobs on the daemon side."""

from datetime import UTC, datetime, timedelta
from unittest import mock

import time_machine
from django.test import TestCase

from apps.hosts.tests.helpers import enroll, make_host, make_user
from apps.operations import handlers
from apps.operations.models import Job, Operation
from apps.operations.services import (
    JobConflict,
    JobNotFound,
    append_job_log,
    claim_job,
    create_operation,
    expire_stale_jobs,
    finish_job,
    next_job,
    report_running_jobs,
    request_host_facts,
)
from apps.operations.services.jobs import HANDLER_FAILED, JOB_EXPIRED, OPERATION_HANDLER_FAILED
from apps.operations.services.reasons import UNPRIVILEGED_CONTAINER, plain_reason

DEPLOY = [(Job.Type.IMAGES_ENSURE, {"images": []}), (Job.Type.LAB_DEPLOY, {"name": "demo"})]


def two_job_operation(host) -> Operation:
    """Create an operation with two jobs in sequence on ``host``."""
    return create_operation(Operation.Kind.LAB_START, host=host, jobs=DEPLOY)


class CreateOperationTests(TestCase):
    """Operations and jobs are created together, jobs numbered in order."""

    def test_jobs_get_their_sequence(self) -> None:
        """The jobs are numbered from 0, queued, on the host of the operation."""
        host = make_host()
        operation = two_job_operation(host)
        jobs = list(operation.jobs.all())
        self.assertEqual([job.sequence for job in jobs], [0, 1])
        self.assertEqual([job.type for job in jobs], [Job.Type.IMAGES_ENSURE, Job.Type.LAB_DEPLOY])
        self.assertTrue(all(job.host == host and job.status == "queued" for job in jobs))
        self.assertEqual(operation.status, Operation.Status.QUEUED)

    def test_jobs_need_a_host(self) -> None:
        """An operation with jobs and no host is refused."""
        with self.assertRaises(ValueError):
            create_operation(Operation.Kind.LAB_START, jobs=DEPLOY)
        self.assertFalse(Operation.objects.exists())

    def test_refresh_reuses_an_active_check(self) -> None:
        """Refresh twice queues one host.facts job."""
        host = make_host()
        user = make_user("admin")
        first = request_host_facts(host, user)
        second = request_host_facts(host, user)
        self.assertEqual(first, second)
        self.assertEqual(first.kind, Operation.Kind.HOST_CHECK)
        self.assertEqual(first.user, user)
        self.assertEqual(list(first.jobs.values_list("type", flat=True)), [Job.Type.HOST_FACTS])
        first.finish(Operation.Status.SUCCEEDED)
        self.assertNotEqual(request_host_facts(host, user), first)


class QueueTests(TestCase):
    """What ``next_job`` hands out: FIFO per host, in sequence."""

    def setUp(self) -> None:
        """Two hosts."""
        self.host = make_host("h1")
        self.other = make_host("h2")

    def test_empty_queue(self) -> None:
        """No job, nothing to hand out."""
        self.assertIsNone(next_job(self.host))

    def test_fifo_and_only_this_host(self) -> None:
        """The oldest ready job of the host comes first; other hosts' jobs never."""
        create_operation(Operation.Kind.HOST_CHECK, host=self.other, jobs=[("host.facts", {})])
        first = request_host_facts(self.host)
        two_job_operation(self.host)
        self.assertEqual(next_job(self.host), first.jobs.get())

    def test_sequence_waits_for_the_previous_job(self) -> None:
        """The second job of an operation waits until the first one succeeded."""
        operation = two_job_operation(self.host)
        first, second = operation.jobs.all()
        self.assertEqual(next_job(self.host), first)
        claim_job(self.host, first.pk)
        self.assertIsNone(next_job(self.host))
        finish_job(self.host, first.pk, "succeeded", {})
        self.assertEqual(next_job(self.host), second)

    def test_jobs_of_a_finished_operation_are_not_handed_out(self) -> None:
        """A failed or cancelled operation leaves its queued jobs alone."""
        operation = two_job_operation(self.host)
        operation.finish(Operation.Status.CANCELLED)
        self.assertIsNone(next_job(self.host))

    def test_waiting_user_holds_the_queue(self) -> None:
        """An operation waiting for the user hands out nothing."""
        operation = two_job_operation(self.host)
        Operation.objects.filter(pk=operation.pk).update(status=Operation.Status.WAITING_USER)
        self.assertIsNone(next_job(self.host))


class ClaimTests(TestCase):
    """Claiming a job."""

    def setUp(self) -> None:
        """A host with a two-job operation."""
        self.host = make_host()
        self.operation = two_job_operation(self.host)
        self.first, self.second = self.operation.jobs.all()

    def test_claim(self) -> None:
        """The job is claimed, counted, and the operation starts."""
        job = claim_job(self.host, self.first.pk)
        self.assertEqual(job.status, Job.Status.CLAIMED)
        self.assertEqual(job.attempt, 1)
        self.assertIsNotNone(job.claimed_at)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.RUNNING)
        self.assertIsNotNone(self.operation.started_at)
        self.assertIn(f"Job images.ensure #{job.pk} claimed", self.operation.log)

    def test_claim_is_idempotent(self) -> None:
        """Claiming again answers the same job, without a second attempt."""
        claim_job(self.host, self.first.pk)
        job = claim_job(self.host, self.first.pk)
        self.assertEqual((job.status, job.attempt), (Job.Status.CLAIMED, 1))

    def test_claim_out_of_sequence(self) -> None:
        """The second job cannot be claimed before the first succeeded."""
        with self.assertRaises(JobConflict):
            claim_job(self.host, self.second.pk)

    def test_claim_by_another_host(self) -> None:
        """Another host's job is not found."""
        with self.assertRaises(JobNotFound):
            claim_job(make_host("h2"), self.first.pk)
        with self.assertRaises(JobNotFound):
            claim_job(self.host, 999999)

    def test_claim_a_finished_job(self) -> None:
        """A finished job cannot be claimed again."""
        claim_job(self.host, self.first.pk)
        finish_job(self.host, self.first.pk, "failed", {}, "boom")
        with self.assertRaises(JobConflict):
            claim_job(self.host, self.first.pk)


class LogAndProgressTests(TestCase):
    """Log lines and heartbeat progress of a held job."""

    def setUp(self) -> None:
        """A host with one queued job."""
        self.host = make_host()
        self.operation = request_host_facts(self.host)
        self.job = self.operation.jobs.get()

    def test_log_needs_a_claim(self) -> None:
        """No log on a job that is not held."""
        with self.assertRaises(JobConflict):
            append_job_log(self.host, self.job.pk, ["early"])

    def test_log_lines_go_to_the_operation(self) -> None:
        """Lines are appended in order, cut when too long, and the job is running."""
        claim_job(self.host, self.job.pk)
        append_job_log(self.host, self.job.pk, ["one", "two"])
        append_job_log(self.host, self.job.pk, ["x" * 5000])
        self.operation.refresh_from_db()
        self.assertRegex(self.operation.log, r"\dZ one\n\S+ two\n")
        self.assertIn("x" * 4000 + "\n", self.operation.log)
        self.assertNotIn("x" * 4001, self.operation.log)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.RUNNING)

    def test_progress_from_the_heartbeat(self) -> None:
        """Held jobs listed in a heartbeat get their progress; others are ignored."""
        claim_job(self.host, self.job.pk)
        queued = two_job_operation(self.host).jobs.first()
        report_running_jobs(self.host, {self.job.pk: {"percent": 40}, queued.pk: {"percent": 1}})
        self.job.refresh_from_db()
        queued.refresh_from_db()
        self.assertEqual((self.job.status, self.job.progress), ("running", {"percent": 40}))
        self.assertEqual((queued.status, queued.progress), ("queued", {}))


class FinishTests(TestCase):
    """Results: the operation follows its jobs."""

    def setUp(self) -> None:
        """A host with a two-job operation, the first job claimed."""
        self.host = make_host()
        self.operation = two_job_operation(self.host)
        self.first, self.second = self.operation.jobs.all()
        claim_job(self.host, self.first.pk)

    def test_all_jobs_succeed(self) -> None:
        """The operation succeeds with its last job."""
        finish_job(self.host, self.first.pk, "succeeded", {"loaded": 1})
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.RUNNING)
        claim_job(self.host, self.second.pk)
        job = finish_job(self.host, self.second.pk, "succeeded", {})
        self.assertIsNotNone(job.finished_at)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.SUCCEEDED)
        self.assertIsNotNone(self.operation.finished_at)

    def test_a_failed_job_fails_the_operation(self) -> None:
        """The error becomes the summary; the next job is never handed out."""
        finish_job(self.host, self.first.pk, "failed", {}, "ErrImageMissing: alpine:3")
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.FAILED)
        self.assertEqual(self.operation.summary, "ErrImageMissing: alpine:3")
        self.assertIn("failed: ErrImageMissing: alpine:3", self.operation.log)
        self.assertIsNone(next_job(self.host))

    def test_unprivileged_container_reason(self) -> None:
        """A setxattr refusal gets its plain-words reason in the log and as the summary."""
        error = (
            'deploy failed: node "r2" deploy: Error response from daemon: failed to setxattr '
            '"/usr/share/doc/seabios/COPYING" for key "security.ima": operation not permitted'
        )
        finish_job(self.host, self.first.pk, "failed", {}, error)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.summary, UNPRIVILEGED_CONTAINER)
        self.assertIn(f"failed: {error}", self.operation.log)
        self.assertIn(f"Reason: {UNPRIVILEGED_CONTAINER}", self.operation.log)
        self.assertEqual(plain_reason("failed to setxattr: no space left"), "")

    def test_same_result_twice(self) -> None:
        """Posting the same status again is accepted and changes nothing."""
        finish_job(self.host, self.first.pk, "succeeded", {"a": 1})
        job = finish_job(self.host, self.first.pk, "succeeded", {"a": 2})
        self.assertEqual(job.result, {"a": 1})

    def test_other_result_after_the_end(self) -> None:
        """Another status on a finished job is a conflict."""
        finish_job(self.host, self.first.pk, "succeeded", {})
        with self.assertRaises(JobConflict):
            finish_job(self.host, self.first.pk, "failed", {}, "late")

    def test_result_needs_a_claim(self) -> None:
        """A result for a queued job is a conflict."""
        with self.assertRaises(JobConflict):
            finish_job(self.host, self.second.pk, "succeeded", {})

    def test_the_error_is_kept_only_on_failure(self) -> None:
        """A succeeded job has no error message."""
        job = finish_job(self.host, self.first.pk, "succeeded", {}, "ignored")
        self.assertEqual(job.error, "")


class HandlerTests(TestCase):
    """Result handlers registered per job type."""

    def setUp(self) -> None:
        """A host with a claimed lab.inspect job, and a clean registry entry."""
        self.host = make_host()
        enroll(self.host)
        operation = create_operation(
            Operation.Kind.LAB_START, host=self.host, jobs=[(Job.Type.LAB_INSPECT, {})]
        )
        self.operation = operation
        self.job = operation.jobs.get()
        claim_job(self.host, self.job.pk)
        patcher = mock.patch.dict(handlers._handlers, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unknown_type_cannot_register(self) -> None:
        """Only known job types have handlers."""
        with self.assertRaises(ValueError):
            handlers.result_handler("lab.fly")

    def test_handler_sees_the_result(self) -> None:
        """The handler gets the finished job."""
        seen = []
        handlers.result_handler(Job.Type.LAB_INSPECT)(lambda job: seen.append(job.result))
        finish_job(self.host, self.job.pk, "succeeded", {"nodes": []})
        self.assertEqual(seen, [{"nodes": []}])

    def test_a_handler_error_fails_the_job(self) -> None:
        """A handler that raises fails the job and the operation, with a generic message."""

        def broken(job):
            raise RuntimeError("bug")

        handlers.result_handler(Job.Type.LAB_INSPECT)(broken)
        with self.assertLogs("apps.operations.services.jobs", "ERROR"):
            job = finish_job(self.host, self.job.pk, "succeeded", {})
        self.assertEqual((job.status, job.error), (Job.Status.FAILED, HANDLER_FAILED))
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.FAILED)


class OperationHandlerTests(TestCase):
    """End handlers of operations: called once when the operation ends."""

    def setUp(self) -> None:
        """A host with a claimed job of a host check, and a clean registry entry."""
        self.host = make_host()
        enroll(self.host)
        self.operation = create_operation(
            Operation.Kind.HOST_CHECK, host=self.host, jobs=[(Job.Type.HOST_FACTS, {})]
        )
        self.job = self.operation.jobs.get()
        claim_job(self.host, self.job.pk)
        patcher = mock.patch.dict(handlers._operation_handlers, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        result = mock.patch.dict(handlers._handlers, {Job.Type.HOST_FACTS: lambda job: None})
        result.start()
        self.addCleanup(result.stop)

    def test_unknown_kind_cannot_register(self) -> None:
        """Only known operation kinds have handlers."""
        with self.assertRaises(ValueError):
            handlers.operation_handler("lab_fly")

    def test_called_at_the_end(self) -> None:
        """Succeeded and failed operations reach their handler, with their status."""
        seen = []
        handlers.operation_handler(Operation.Kind.HOST_CHECK)(
            lambda operation: seen.append(operation.status)
        )
        finish_job(self.host, self.job.pk, "failed", {}, "boom")
        self.assertEqual(seen, [Operation.Status.FAILED])

    def test_a_handler_error_is_logged(self) -> None:
        """A handler that raises leaves the status and logs a line."""

        def broken(operation):
            raise RuntimeError("bug")

        handlers.operation_handler(Operation.Kind.HOST_CHECK)(broken)
        with self.assertLogs("apps.operations.services.jobs", "ERROR"):
            finish_job(self.host, self.job.pk, "succeeded", {})
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.SUCCEEDED)
        self.assertIn(OPERATION_HANDLER_FAILED, self.operation.log)


class OperationModelTests(TestCase):
    """Operation helpers."""

    def test_finish_needs_a_final_status(self) -> None:
        """``finish`` refuses a non-final status."""
        operation = create_operation(Operation.Kind.HOST_CHECK)
        with self.assertRaises(ValueError):
            operation.finish(Operation.Status.RUNNING)
        operation.finish(Operation.Status.SUCCEEDED, "done")
        self.assertEqual(str(operation), f"Check host #{operation.pk} (succeeded)")
        self.assertFalse(operation.is_active)


T0 = datetime(2026, 10, 22, 9, 0, tzinfo=UTC)


class ExpiryTests(TestCase):
    """Held jobs without a sign of life for 10 min are expired, with frozen time."""

    def setUp(self) -> None:
        """A host and a two-job operation whose first job is claimed at T0."""
        with time_machine.travel(T0, tick=False):
            self.host = make_host()
            enroll(self.host)
            self.operation = two_job_operation(self.host)
            self.first, self.second = self.operation.jobs.all()
            claim_job(self.host, self.first.pk)

    def expire_at(self, minutes: float) -> list[int]:
        """Run the expiry ``minutes`` after T0."""
        with time_machine.travel(T0 + timedelta(minutes=minutes), tick=False):
            return expire_stale_jobs()

    def test_claimed_job_expires_after_ten_minutes(self) -> None:
        """Kept at 10 min, expired after; the operation fails, the next job stays queued."""
        self.assertEqual(self.expire_at(10), [])
        self.assertEqual(self.expire_at(10.1), [self.first.pk])
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, Job.Status.EXPIRED)
        self.assertEqual(self.first.error, JOB_EXPIRED)
        self.assertEqual(self.first.finished_at, T0 + timedelta(minutes=10.1))
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.FAILED)
        self.assertEqual(self.operation.summary, JOB_EXPIRED)
        self.assertIn(f"#{self.first.pk} expired", self.operation.log)
        self.second.refresh_from_db()
        self.assertEqual(self.second.status, Job.Status.QUEUED)
        self.assertIsNone(next_job(self.host))
        self.assertEqual(self.expire_at(20), [])

    def test_signs_of_life_keep_the_job(self) -> None:
        """A heartbeat that lists the job, or a log line, pushes the expiry back."""
        with time_machine.travel(T0 + timedelta(minutes=8), tick=False):
            report_running_jobs(self.host, {self.first.pk: {"percent": 50}})
        self.assertEqual(self.expire_at(15), [])
        with time_machine.travel(T0 + timedelta(minutes=17), tick=False):
            append_job_log(self.host, self.first.pk, ["still here"])
        self.assertEqual(self.expire_at(26), [])
        self.assertEqual(self.expire_at(27.5), [self.first.pk])

    def test_late_result_is_refused(self) -> None:
        """The daemon posting a result for an expired job gets a conflict."""
        self.expire_at(11)
        with self.assertRaises(JobConflict):
            finish_job(self.host, self.first.pk, Job.Status.SUCCEEDED, {})
        self.assertEqual(Job.objects.get(pk=self.first.pk).status, Job.Status.EXPIRED)

    def test_queued_jobs_never_expire(self) -> None:
        """A job waiting in the queue of an offline host waits as long as needed."""
        with time_machine.travel(T0, tick=False):
            waiting = request_host_facts(make_host("h2"), None)
        self.expire_at(60 * 24)
        self.assertEqual(waiting.jobs.get().status, Job.Status.QUEUED)


class LateResultTests(TestCase):
    """A result that arrives after the expiry (a network cut longer than the 10 minutes the daemon
    retries in): accepted for a job that records what a tool answered, with the operation
    corrected; refused, with the reason, in every other case."""

    def setUp(self) -> None:
        with time_machine.travel(T0, tick=False):
            self.host = make_host()
            enroll(self.host)
            self.operation = create_operation(
                Operation.Kind.TOOL_PROVISION,
                host=self.host,
                jobs=[(Job.Type.TOOL_PROVISION, {"lab": "demo"})],
                options={"instance": "tool1", "instance_id": 0, "auto": True},
            )
            self.job = self.operation.jobs.get()
            claim_job(self.host, self.job.pk)

    def expire_at(self, minutes: float) -> None:
        with time_machine.travel(T0 + timedelta(minutes=minutes), tick=False):
            expire_stale_jobs()

    def post(self, minutes: float, status="succeeded", result=None, error=""):
        with time_machine.travel(T0 + timedelta(minutes=minutes), tick=False):
            return finish_job(self.host, self.job.pk, status, result or {"steps": []}, error)

    def test_accepted_within_thirty_minutes_and_the_operation_is_corrected(self) -> None:
        self.expire_at(11)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.FAILED)
        job = self.post(25)
        self.assertEqual(job.status, Job.Status.SUCCEEDED)
        self.assertEqual(job.error, "")
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(self.operation.summary, "")
        self.assertIn(
            "came 14 minutes after it was declared lost: it is accepted", self.operation.log
        )
        self.assertIn("succeeded.", self.operation.log)

    def test_the_end_of_operation_handler_runs_again_so_the_chain_goes_on(self) -> None:
        seen = []
        original = handlers.operation_handler_for(Operation.Kind.TOOL_PROVISION)
        handlers.operation_handler(Operation.Kind.TOOL_PROVISION)(lambda op: seen.append(op.status))
        self.addCleanup(lambda: handlers.operation_handler(Operation.Kind.TOOL_PROVISION)(original))
        self.expire_at(11)
        self.post(20)
        self.assertEqual(
            seen, ["failed", "succeeded"], "expired, then corrected by the late result"
        )

    def test_a_late_failure_replaces_the_expiry_with_the_real_error(self) -> None:
        self.expire_at(11)
        job = self.post(15, "failed", error="step 3 (Device): answered 400")
        self.assertEqual(job.status, Job.Status.FAILED)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.FAILED)
        self.assertEqual(self.operation.summary, "step 3 (Device): answered 400")

    def test_refused_after_thirty_minutes(self) -> None:
        self.expire_at(11)
        with self.assertRaises(JobConflict) as caught:
            self.post(11 + 31)
        self.assertIn("expired 31 minutes ago, more than 30", str(caught.exception))
        self.assertIn("too late", str(caught.exception))
        self.assertEqual(Job.objects.get(pk=self.job.pk).status, Job.Status.EXPIRED)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.status, Operation.Status.FAILED)

    def test_the_boundary_is_thirty_minutes(self) -> None:
        self.expire_at(10.5)
        self.assertEqual(self.post(10.5 + 30).status, Job.Status.SUCCEEDED)

    def test_refused_for_a_job_that_drives_the_state_of_a_lab(self) -> None:
        with time_machine.travel(T0, tick=False):
            host = make_host("h3")
            enroll(host)
            op = create_operation(
                Operation.Kind.LAB_START, host=host, jobs=[(Job.Type.LAB_DEPLOY, {"name": "x"})]
            )
            job = op.jobs.get()
            claim_job(host, job.pk)
        with time_machine.travel(T0 + timedelta(minutes=11), tick=False):
            expire_stale_jobs()
        with (
            time_machine.travel(T0 + timedelta(minutes=12), tick=False),
            self.assertRaises(JobConflict) as caught,
        ):
            finish_job(host, job.pk, "succeeded", {})
        self.assertIn("drives the state of a lab", str(caught.exception))
        self.assertIn("run it again", str(caught.exception))

    def test_refused_when_something_else_ran_since(self) -> None:
        self.expire_at(11)
        with time_machine.travel(T0 + timedelta(minutes=12), tick=False):
            create_operation(
                Operation.Kind.TOOL_PROVISION,
                host=self.host,
                jobs=[(Job.Type.TOOL_PROVISION, {"lab": "demo"})],
            )
        with self.assertRaises(JobConflict) as caught:
            self.post(15)
        self.assertIn("something else was run on the host since", str(caught.exception))

    def test_a_read_run_since_does_not_matter(self) -> None:
        self.expire_at(11)
        with time_machine.travel(T0 + timedelta(minutes=12), tick=False):
            create_operation(
                Operation.Kind.CONTAINER_LOGS,
                host=self.host,
                jobs=[(Job.Type.CONTAINER_LOGS, {"name": "x"})],
            )
        self.assertEqual(self.post(15).status, Job.Status.SUCCEEDED)

    def test_refused_when_the_operation_failed_for_another_reason(self) -> None:
        with time_machine.travel(T0, tick=False):
            op = create_operation(
                Operation.Kind.TOOL_PROVISION,
                host=self.host,
                jobs=[(Job.Type.TOOL_PROVISION, {"a": 1}), (Job.Type.TOOL_PROVISION, {"b": 2})],
            )
        first, second = op.jobs.all()
        Operation.objects.filter(pk=self.operation.pk).update(status=Operation.Status.SUCCEEDED)
        Job.objects.filter(pk=second.pk).update(status=Job.Status.FAILED)
        Job.objects.filter(pk=first.pk).update(
            status=Job.Status.EXPIRED, finished_at=T0 + timedelta(minutes=1)
        )
        Operation.objects.filter(pk=op.pk).update(status=Operation.Status.FAILED)
        with (
            time_machine.travel(T0 + timedelta(minutes=5), tick=False),
            self.assertRaises(JobConflict) as caught,
        ):
            finish_job(self.host, first.pk, "succeeded", {})
        self.assertIn("for another reason", str(caught.exception))

    def test_the_same_late_result_posted_again_is_answered_as_it_is(self) -> None:
        self.expire_at(11)
        self.post(15)
        again = self.post(16)
        self.assertEqual(again.status, Job.Status.SUCCEEDED)
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.log.count("it is accepted"), 1)

    def test_a_job_still_held_is_unchanged(self) -> None:
        self.assertEqual(self.post(5).status, Job.Status.SUCCEEDED)
        self.assertNotIn("it is accepted", Operation.objects.get(pk=self.operation.pk).log)
