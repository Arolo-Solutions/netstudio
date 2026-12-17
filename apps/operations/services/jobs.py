"""The life of a job on the daemon side: hand out, claim, log, progress, result.

Called by ``apps.daemonapi`` for the authenticated host. A job of another host is reported as
not found, so that a daemon never learns about other hosts' jobs.
"""

import logging
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.hosts.models import Host
from apps.operations.handlers import handler_for, operation_handler_for, scrubber_for
from apps.operations.models import READ_KINDS, Job, Operation
from apps.operations.services.reasons import plain_reason

logger = logging.getLogger(__name__)

#: Longest log line kept; longer lines are cut.
MAX_LOG_LINE = 4000
#: Message of a job whose result NetStudio could not apply.
HANDLER_FAILED = "NetStudio could not apply the result of the job; see the server logs."
#: Log line of an operation whose end NetStudio could not apply.
OPERATION_HANDLER_FAILED = "NetStudio could not apply the end of the operation; see the logs."
#: A held job without any sign of life for this long is ``expired``.
EXPIRE_AFTER = timedelta(minutes=10)
#: A result that arrives for an expired job is still accepted for this long after the expiry
#: (a network cut longer than the 10 minutes the daemon retries in is not a lost job).
LATE_RESULT_WINDOW = timedelta(minutes=30)
#: The operations whose job can have its result accepted late: they record what a tool or the
#: host answered and do not drive the state of a lab (a late deploy or stop could land on a lab
#: that was changed since).
LATE_RESULT_KINDS = (Operation.Kind.TOOL_PROVISION, *READ_KINDS)
#: Message of an expired job.
JOB_EXPIRED = "No news of the job from the daemon for 10 minutes: it is considered lost."


class JobNotFound(Exception):
    """The job does not exist or belongs to another host."""


class JobConflict(Exception):
    """The job is not in a state that allows the call."""


#: Job statuses a running operation goes past: a failed job is one only when its operation did
#: not fail with it (``_advance``: the user went on without it).
GONE_PAST = (Job.Status.SUCCEEDED, Job.Status.FAILED)


def _upgrading(host: Host) -> bool:
    """Return True from the queueing of ``daemon.upgrade`` until the new daemon reports or the
    update fails: no lab operation must start on a daemon about to restart."""
    return (
        Host.objects.filter(pk=host.pk, daemon_upgrade_started_at__isnull=False).exists()
        or Operation.objects.filter(
            host=host,
            kind=Operation.Kind.DAEMON_UPGRADE,
            status__in=Operation.ACTIVE_STATUSES,
        ).exists()
    )


def _queue(host: Host):
    """Return the jobs of ``host`` that can be handed out, oldest first (FIFO).

    A job is ready when it is queued, its operation is queued or running, and every job
    before it in the operation succeeded, or failed and the operation went on (the
    user stopped anyway after a failed ``config.save``). While the daemon of the host
    updates itself, only ``daemon.upgrade`` is handed out: the rest waits for the new daemon.
    """
    earlier_not_done = Job.objects.filter(
        operation=OuterRef("operation"), sequence__lt=OuterRef("sequence")
    ).exclude(status__in=GONE_PAST)
    queue = (
        Job.objects.filter(
            host=host,
            status=Job.Status.QUEUED,
            operation__status__in=[Operation.Status.QUEUED, Operation.Status.RUNNING],
        )
        .exclude(Exists(earlier_not_done))
        .order_by("id")
    )
    if _upgrading(host):
        queue = queue.filter(type=Job.Type.DAEMON_UPGRADE)
    return queue


def next_job(host: Host) -> Job | None:
    """Return the next job ``host`` should run, or None. Nothing is reserved: see claim."""
    return _queue(host).first()


def _held_job(host: Host, job_id: int) -> Job:
    """Return job ``job_id`` of ``host``, locked, or raise ``JobNotFound``."""
    job = Job.objects.select_for_update().filter(pk=job_id, host=host).first()
    if job is None:
        raise JobNotFound(job_id)
    return job


def claim_job(host: Host, job_id: int) -> Job:
    """Claim job ``job_id`` for the daemon of ``host``; idempotent for the same daemon.

    Raise ``JobConflict`` when the job is not ready to run or is already over.
    """
    now = timezone.now()
    with transaction.atomic():
        job = _held_job(host, job_id)
        if job.is_held:
            return job
        if not _queue(host).filter(pk=job.pk).exists():
            raise JobConflict(f"Job {job_id} is {job.status} and cannot be claimed.")
        job.status = Job.Status.CLAIMED
        job.claimed_at = job.heartbeat_at = now
        job.attempt += 1
        job.log_seq = 0
        job.save(
            update_fields=[
                "status",
                "claimed_at",
                "heartbeat_at",
                "attempt",
                "log_seq",
                "updated_at",
            ]
        )
        operation = Operation.objects.select_for_update().get(pk=job.operation_id)
        operation.mark_running(now)
        operation.append_log([f"Job {job.type} #{job.pk} claimed by the daemon of {host.name}."])
    logger.info("Job %s (%s) claimed by host %s", job.pk, job.type, host.pk)
    return job


def _mark_running(job: Job, now, progress: dict[str, Any] | None = None) -> None:
    """Record a sign of life of a held job: ``running``, ``heartbeat_at`` and ``progress``."""
    job.status = Job.Status.RUNNING
    job.heartbeat_at = now
    fields = ["status", "heartbeat_at", "updated_at"]
    if progress is not None:
        job.progress = progress
        fields.append("progress")
    job.save(update_fields=fields)


def append_job_log(host: Host, job_id: int, lines: list[str], seq: int | None = None) -> None:
    """Append the log ``lines`` of a held job to its operation log.

    ``seq`` is the number of the first line within the claim (1, 2...; None from a daemon that
    does not number them). Lines up to ``Job.log_seq`` are stored already: a call sent again
    after a lost answer adds nothing twice. A gap means the daemon dropped lines while
    NetStudio was unreachable: one line says how many.
    """
    with transaction.atomic():
        job = _held_job(host, job_id)
        if not job.is_held:
            raise JobConflict(f"Job {job_id} is {job.status}: no log accepted.")
        _mark_running(job, timezone.now())
        if seq is None:
            seq = job.log_seq + 1
        new = lines[max(0, job.log_seq + 1 - seq) :]
        if not new:
            return
        stored = [line[:MAX_LOG_LINE] for line in new]
        if seq > job.log_seq + 1:
            lost = seq - job.log_seq - 1
            stored.insert(0, f"({lost} log lines lost while NetStudio was unreachable)")
        job.log_seq = seq + len(lines) - 1
        job.save(update_fields=["log_seq"])
        job.operation.append_log(stored)


def report_running_jobs(host: Host, progress_by_id: dict[int, dict[str, Any]]) -> None:
    """Record the jobs a heartbeat lists as running, with their progress.

    Ids that are not held by ``host`` are ignored.
    """
    if not progress_by_id:
        return
    now = timezone.now()
    with transaction.atomic():
        jobs = Job.objects.select_for_update().filter(
            host=host, pk__in=progress_by_id, status__in=Job.HELD_STATUSES
        )
        for job in jobs:
            _mark_running(job, now, progress_by_id[job.pk])


def cancel_held_jobs(operation: Operation, reason: str, now=None) -> list[int]:
    """Fail the jobs of ``operation`` a daemon holds, so that the daemon stops them.

    The daemon learns it from the answer of its next heartbeat (``stale_job_ids``) or from the
    refusal of its next log call (409). Return the ids. The operation itself is ended by the
    caller.
    """
    now = now or timezone.now()
    ids = []
    for job in Job.objects.select_for_update().filter(
        operation=operation, status__in=Job.HELD_STATUSES
    ):
        job.status = Job.Status.FAILED
        job.error = reason
        job.finished_at = now
        job.save(update_fields=["status", "error", "finished_at", "updated_at"])
        ids.append(job.pk)
    return ids


def stale_job_ids(host: Host, reported: Iterable[int]) -> list[int]:
    """Return the ``reported`` running job ids of ``host`` that it no longer holds.

    A job NetStudio ended while the daemon still runs it (a start cancelled by a stop) is
    one of them: the daemon cancels its handler.
    """
    reported = list(reported)
    if not reported:
        return []
    held = set(
        Job.objects.filter(host=host, pk__in=reported, status__in=Job.HELD_STATUSES).values_list(
            "pk", flat=True
        )
    )
    return sorted(set(reported) - held)


def _apply_handler(job: Job) -> None:
    """Run the result handler of the job type; a handler error fails the job."""
    handler = handler_for(job.type)
    if handler is None:
        return
    try:
        with transaction.atomic():
            handler(job)
    except Exception:
        logger.exception("Result handler of job %s (%s) failed", job.pk, job.type)
        job.status = Job.Status.FAILED
        job.error = HANDLER_FAILED
        job.save(update_fields=["status", "error", "updated_at"])


def _apply_operation_handler(operation: Operation) -> None:
    """Run the end handler of the operation kind; an error is logged, the status stays."""
    handler = operation_handler_for(operation.kind)
    if handler is None:
        return
    try:
        with transaction.atomic():
            handler(operation)
    except Exception:
        logger.exception("End handler of operation %s (%s) failed", operation.pk, operation.kind)
        operation.append_log([OPERATION_HANDLER_FAILED])


def _advance(operation: Operation, job: Job, now) -> None:
    """Fail the operation with a failed job, or end it when its last job succeeded.

    An operation that waits for the user or for more jobs (``awaits_more_jobs``) goes on; so
    does one whose result handler put it in ``waiting_user`` for a failed job (``config.save``
    of a stop).
    """
    if not operation.is_active:
        return
    if job.status != Job.Status.SUCCEEDED:
        verb = "expired" if job.status == Job.Status.EXPIRED else "failed"
        reason = plain_reason(job.error)
        lines = [f"Job {job.type} #{job.pk} {verb}: {job.error or 'no message'}"]
        operation.append_log([*lines, f"Reason: {reason}"] if reason else lines)
        if operation.status == Operation.Status.WAITING_USER:
            return  # its result handler turned the failure into a question (config.save)
        summary = reason or job.error or f"{job.type} failed"
        operation.finish(Operation.Status.FAILED, summary, now)
        _apply_operation_handler(operation)
        return
    operation.append_log([f"Job {job.type} #{job.pk} succeeded."])
    if operation.awaits_more_jobs:
        return
    if not operation.jobs.exclude(status__in=GONE_PAST).exists():
        operation.finish(Operation.Status.SUCCEEDED, now=now)
        _apply_operation_handler(operation)


def finish_job(
    host: Host, job_id: int, status: str, result: dict[str, Any], error: str = ""
) -> Job:
    """Record the final ``status`` of a held job with its ``result`` and ``error``.

    Posting the same status again answers the job as it is (the daemon may retry after a lost
    response); any other call on a finished job, or on a job not claimed, is a conflict.
    """
    if status not in Job.RESULT_STATUSES:
        raise ValueError(f"{status} is not a result status")
    now = timezone.now()
    with transaction.atomic():
        job = _held_job(host, job_id)
        if job.is_finished and job.status == status:
            return job
        late = job.status == Job.Status.EXPIRED
        late_minutes = int((now - (job.finished_at or now)).total_seconds() // 60)
        if late:
            problem = late_result_problem(job, now)
            if problem:
                raise JobConflict(problem)
        elif not job.is_held:
            raise JobConflict(f"Job {job_id} is {job.status}: no result accepted.")
        job.status = status
        scrub = scrubber_for(job.type)
        job.private_result = result  # for the result handler only: never saved
        job.result = scrub(result) if scrub else result
        job.error = error if status == Job.Status.FAILED else ""
        job.finished_at = job.heartbeat_at = now
        job.save(
            update_fields=["status", "result", "error", "finished_at", "heartbeat_at", "updated_at"]
        )
        _apply_handler(job)
        operation = Operation.objects.select_for_update().get(pk=job.operation_id)
        if late:
            _reopen(operation, job, late_minutes)
        _advance(operation, job, now)
    logger.info("Job %s (%s) of host %s %s", job.pk, job.type, host.pk, job.status)
    return job


def late_result_problem(job: Job, now) -> str:
    """Say why the result of an expired ``job`` is refused, or return "" when it is accepted.

    Accepted (``finish_job``): the job expired less than ``LATE_RESULT_WINDOW`` ago; its operation
    is of a kind that does not drive a lab (``LATE_RESULT_KINDS``); the operation is still open, or
    failed only because of this expiry; and nothing else was run on the lab (or the host) since.
    The result then replaces the expiry: the operation ends as if it had arrived in time.
    """
    expired_for = now - (job.finished_at or now)
    minutes = int(expired_for.total_seconds() // 60)
    if expired_for > LATE_RESULT_WINDOW:
        return (
            f"Job {job.pk} expired {minutes} minutes ago, more than"
            f" {int(LATE_RESULT_WINDOW.total_seconds() // 60)}: its result comes too late and is"
            " not accepted."
        )
    operation = Operation.objects.get(pk=job.operation_id)
    if operation.kind not in LATE_RESULT_KINDS:
        return (
            f"Job {job.pk} expired {minutes} minutes ago and {operation.get_kind_display()} drives"
            " the state of a lab: a late result is not applied, check the lab and run it again."
        )
    if not operation.is_active:
        others = operation.jobs.exclude(pk=job.pk).filter(
            status__in=(Job.Status.FAILED, Job.Status.EXPIRED)
        )
        if operation.status != Operation.Status.FAILED or others.exists():
            return (
                f"Job {job.pk} expired and its operation ended {operation.get_status_display()}"
                " for another reason: the late result is not accepted."
            )
    since = Operation.objects.filter(created_at__gt=operation.created_at).exclude(pk=operation.pk)
    since = (
        since.filter(lab=operation.lab) if operation.lab_id else since.filter(host=operation.host)
    )
    if since.exclude(kind__in=READ_KINDS).exists():
        return (
            f"Job {job.pk} expired {minutes} minutes ago and something else was run on"
            f" {'the lab' if operation.lab_id else 'the host'} since: the late result is not"
            " accepted."
        )
    return ""


def _reopen(operation: Operation, job: Job, minutes: int) -> None:
    """Take back the failure an expiry caused, before the late result decides the operation."""
    operation.append_log(
        [
            f"The result of job {job.type} #{job.pk} came {minutes} minutes after it was declared"
            " lost: it is accepted."
        ]
    )
    if not operation.is_active:
        operation.status = Operation.Status.RUNNING
        operation.finished_at = None
        operation.summary = ""
        operation.save(update_fields=["status", "finished_at", "summary", "updated_at"])


def expire_stale_jobs(now=None) -> list[int]:
    """Expire the jobs held by a daemon without a sign of life for 10 min.

    Each one fails its operation. Return the ids of the expired jobs. A result posted for an
    expired job later is refused (``JobConflict``).
    """
    now = now or timezone.now()
    stale = Job.objects.filter(
        status__in=Job.HELD_STATUSES, heartbeat_at__lt=now - EXPIRE_AFTER
    ).values_list("pk", flat=True)
    expired = []
    for job_id in stale:
        with transaction.atomic():
            job = (
                Job.objects.select_for_update()
                .filter(
                    pk=job_id, status__in=Job.HELD_STATUSES, heartbeat_at__lt=now - EXPIRE_AFTER
                )
                .first()
            )
            if job is None:
                continue
            job.status = Job.Status.EXPIRED
            job.error = JOB_EXPIRED
            job.finished_at = now
            job.save(update_fields=["status", "error", "finished_at", "updated_at"])
            operation = Operation.objects.select_for_update().get(pk=job.operation_id)
            _advance(operation, job, now)
        logger.warning("Job %s (%s) of host %s expired", job.pk, job.type, job.host_id)
        expired.append(job.pk)
    return expired
