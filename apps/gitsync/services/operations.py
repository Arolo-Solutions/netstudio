"""Git operations of a lab as ``Operation`` rows (Activity).

``git_commit``, ``git_push`` and ``git_pull`` are operations whose work runs in a Celery task,
not in a ``Job``. One Git operation at a time per lab (partial unique index of ``Operation``);
Git operations do not wait for lab operations and do not block them.

What each one did is kept in ``options["result"]`` for the activity title, and in ``summary``
for the toast and the activity.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.gitsync.models import GitRemote
from apps.gitsync.services.commit import commit
from apps.gitsync.services.errors import GitBusy, GitError
from apps.gitsync.services.pull import pull
from apps.gitsync.services.push import push
from apps.gitsync.services.run import GitCommandError, message_lines
from apps.labs.models import Lab, NodeConfig
from apps.operations.models import Operation
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)

GIT_KINDS = (Operation.Kind.GIT_COMMIT, Operation.Kind.GIT_PUSH, Operation.Kind.GIT_PULL)
#: Summary of a Git operation whose task was lost (``sweep_lost_git_operations``).
LOST = (
    "The Git operation did not finish (the NetStudio worker stopped or lost its task): run it"
    " again."
)


def lost_after() -> timedelta:
    """Return how long a Git operation may go without a log line before it counts as lost.

    A run makes a few network calls (fetch, push), each cut at ``GIT_TIMEOUT``, and local
    calls that take seconds: 20 timeouts, and at least 30 minutes, is far above a healthy run.
    """
    return timedelta(seconds=max(1800, 20 * settings.GIT_TIMEOUT))


def active_git_operation(lab: Lab) -> Operation | None:
    """Return the Git operation of ``lab`` queued or running, if any."""
    return (
        Operation.objects.filter(lab=lab, kind__in=GIT_KINDS, status__in=Operation.ACTIVE_STATUSES)
        .order_by("-created_at")
        .first()
    )


def failed_git_operation(lab: Lab) -> Operation | None:
    """Return the last Git operation of ``lab`` when it failed (the bar says why)."""
    last = Operation.objects.filter(lab=lab, kind__in=GIT_KINDS).order_by("-created_at").first()
    if last is None or last.status != Operation.Status.FAILED:
        return None
    return last


def start_git_operation(lab: Lab, user, kind: str, options: dict) -> Operation:
    """Create the Git operation ``kind`` of ``lab`` and queue its task once committed.

    Raises ``GitBusy`` when another Git operation of the lab is not over.
    """
    if kind not in GIT_KINDS:
        raise ValueError(f"{kind} is not a Git operation")
    try:
        with transaction.atomic():
            operation = create_operation(kind, lab=lab, user=user, options=options)
    except IntegrityError:
        raise GitBusy("Another Git operation is running on this lab: wait for it to end.") from None
    # Imported here: the task module imports this one.
    from apps.gitsync.tasks.operations import run_git_operation

    transaction.on_commit(lambda: run_git_operation.delay(operation.pk))
    return operation


def _nodes(items: list[str]) -> str:
    """Return ``spine1 v6, fw1 v2``, or ``5 nodes`` beyond three."""
    if len(items) > 3:
        return f"{len(items)} nodes"
    return ", ".join(items)


def _parts(result) -> str:
    """Return ``spine1 v6, topology, 2 node files``: what the commit changed."""
    parts = [_nodes(result.committed)] if result.committed else []
    if result.topology:
        parts.append("topology")
    if result.files:
        count = len(result.files)
        parts.append(f"{count} node file{'s' if count > 1 else ''}")
    return ", ".join(parts)


def run_commit(operation: Operation, remote: GitRemote, log) -> tuple[str, str]:
    """Run a ``git_commit`` operation; return its final status and summary."""
    options = operation.options
    wanted = {int(node): int(config) for node, config in options.get("items", [])}
    configs = NodeConfig.objects.filter(
        pk__in=wanted.values(), node__lab=remote.lab, node__in=remote.lab.nodes.with_configs()
    ).select_related("node", "node__template")
    items = [
        (config.node, config)
        for config in sorted(configs, key=lambda item: item.node.name)
        if wanted.get(config.node_id) == config.pk
    ]
    if wanted and not items:
        raise GitError("None of the chosen versions exists any more.")
    message = options.get("message", "")
    result = commit(remote, operation.user, items, message, bool(options.get("push")), log)
    push = bool(options.get("push")) and not remote.read_only
    record = {
        "commit": result.short,
        "nodes": result.committed,
        "topology": result.topology,
        "files": result.files,
        "pushed": bool(result.push and result.push.pushed),
        "push_error": result.push_error,
    }
    _save_result(operation, record)
    if not result.sha:
        return Operation.Status.SUCCEEDED, (
            "No change: the chosen versions, the topology and the node files are already committed."
        )
    summary = f"Commit {result.short} recorded: {_parts(result)}"
    if result.push_error:
        return Operation.Status.FAILED, f"{summary}. {result.push_error}"
    if record["pushed"]:
        return Operation.Status.SUCCEEDED, f"{summary}, pushed to {remote.branch}."
    if push:
        return Operation.Status.SUCCEEDED, f"{summary}. Nothing to push."
    if options.get("push"):
        # Queued with a push, then a connection test found read-only access before it ran.
        return Operation.Status.SUCCEEDED, f"{summary}, not pushed: read-only access."
    return Operation.Status.SUCCEEDED, f"{summary}, not pushed."


def run_push(operation: Operation, remote: GitRemote, log) -> tuple[str, str]:
    """Run a ``git_push`` operation; return its final status and summary."""
    result = push(remote, operation.user, log)
    _save_result(operation, {"old": result.old[:7], "new": result.new[:7], "pushed": result.pushed})
    if not result.pushed:
        return Operation.Status.SUCCEEDED, "Nothing to push."
    old = result.old[:7] or "(new branch)"
    return Operation.Status.SUCCEEDED, f"Pushed to {remote.branch}: {old}..{result.new[:7]}."


def run_pull(operation: Operation, remote: GitRemote, log) -> tuple[str, str]:
    """Run a ``git_pull`` operation; return its final status and summary."""
    options = operation.options
    result = pull(
        remote,
        operation.user,
        dict(options.get("resolutions", {})),
        options.get("expected_remote_head", ""),
        log,
    )
    _save_result(
        operation,
        {"commits": result.commits, "versions": result.versions, "ignored": result.ignored},
    )
    plural = "s" if result.commits != 1 else ""
    if not result.head:
        return Operation.Status.SUCCEEDED, "Nothing to pull."
    if not result.versions:
        summary = (
            f"Pulled {result.commits} commit{plural}. No configuration changes, "
            f"the lab is now at {result.pulled[:7]}."
        )
    elif not result.commits:
        summary = (
            f"Pulled from the repository: {', '.join(result.versions)} (origin Git). "
            "Used at the next start."
        )
    else:
        summary = (
            f"Pulled {result.commits} commit{plural}: {', '.join(result.versions)} (origin Git). "
            "Used at the next start."
        )
    # Name what the pull left out (B2-5): a folder past the limits, a file of no node.
    # Non-ASCII in a version vrnetlab types on the console.
    return Operation.Status.SUCCEEDED, " ".join(
        filter(None, [summary, result.ignored_text, *result.warnings])
    )


def _save_result(operation: Operation, record: dict) -> None:
    """Keep what the operation did in ``options["result"]`` (activity title)."""
    operation.options = {**operation.options, "result": record}
    operation.save(update_fields=["options", "updated_at"])


RUNNERS = {
    Operation.Kind.GIT_COMMIT: run_commit,
    Operation.Kind.GIT_PUSH: run_push,
    Operation.Kind.GIT_PULL: run_pull,
}


def run_operation(operation: Operation) -> None:
    """Run the Git operation ``operation`` and finish it; a failure changes nothing and says why."""
    if operation.status != Operation.Status.QUEUED:
        return
    # The claim is one conditional UPDATE: a sweep that failed the operation meanwhile wins.
    now = timezone.now()
    claimed = Operation.objects.filter(pk=operation.pk, status=Operation.Status.QUEUED).update(
        status=Operation.Status.RUNNING, started_at=now, updated_at=now
    )
    if not claimed:
        operation.refresh_from_db(fields=["status", "summary"])
        return
    operation.status, operation.started_at = Operation.Status.RUNNING, now

    def log(line: str) -> None:
        operation.append_log([f"git: {line}"])

    remote = GitRemote.objects.filter(lab_id=operation.lab_id).select_related("lab").first()
    try:
        if remote is None:
            raise GitError("The lab is not linked to a Git repository any more.")
        status, summary = RUNNERS[operation.kind](operation, remote, log)
    except GitError as exc:
        if isinstance(exc, GitCommandError):
            # The whole message of git, scrubbed: the summary keeps only the reason.
            for line in message_lines(exc.stderr):
                log(line)
        log(f"failed: {exc}")
        _finish(operation, Operation.Status.FAILED, str(exc))
        logger.info("Git operation %s failed: %s", operation.pk, exc)
        return
    except Exception:
        logger.exception("Git operation %s failed", operation.pk)
        log("failed: unexpected error, see the server logs")
        _finish(operation, Operation.Status.FAILED, "Unexpected error: see the server logs.")
        return
    log(summary)
    _finish(operation, status, summary)


def _finish(operation: Operation, status: str, summary: str) -> None:
    """End ``operation`` unless the sweep ended it meanwhile (its failure then stays)."""
    with transaction.atomic():
        current = Operation.objects.select_for_update().get(pk=operation.pk)
        if not current.is_active:
            operation.status, operation.summary = current.status, current.summary
            logger.warning("Git operation %s already %s: result dropped", operation.pk, status)
            return
        operation.finish(status, summary)


def sweep_lost_git_operations(now=None) -> list[int]:
    """Fail the Git operations silent for ``lost_after()``: their task was lost.

    The unique index allows one active Git operation per lab, so a lost task would refuse every
    later commit, push or pull of the lab. Return the ids of the operations failed. A task that
    arrives later finds its operation over and does nothing (``run_operation``).
    """
    idle_before = (now or timezone.now()) - lost_after()
    stale = Operation.objects.filter(
        kind__in=GIT_KINDS, status__in=Operation.ACTIVE_STATUSES, updated_at__lt=idle_before
    ).values_list("pk", flat=True)
    failed = []
    for pk in stale:
        with transaction.atomic():
            operation = (
                Operation.objects.select_for_update()
                .filter(pk=pk, status__in=Operation.ACTIVE_STATUSES, updated_at__lt=idle_before)
                .first()
            )
            if operation is None:
                continue
            operation.append_log([f"git: failed: {LOST}"])
            operation.finish(Operation.Status.FAILED, LOST)
        logger.warning("Git operation %s failed: its task was lost", pk)
        failed.append(pk)
    return failed
