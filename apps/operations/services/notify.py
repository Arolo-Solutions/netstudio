"""End-of-operation notifications on every page: long operations notify the user
when they end (a toast in the app).

The shell (``base.html``) polls ``operations:ended``; each poll answers the long operations the
user asked for that ended since the previous one, as one ``notify`` toast. The lab page already
notifies the end of the operation it shows (``labs.views.lifecycle.LabLiveView``): operations of
the lab whose page is open are passed over, so the same end is not told twice.

The cursor lives in the session and moves only when something ended, so that a poll that finds
nothing writes nothing (and does not keep an idle session alive).

The same poll tells the people a lab is shared with that someone started an Apply now on it:
once per redeploy, the ones ``redeploy_lab`` listed in
``Operation.options["notified"]``. On the page of that lab, the progress panel says it instead
(``redeploy-notice``).
"""

from datetime import datetime, timedelta

from django.contrib.sessions.backends.base import SessionBase
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.operations.models import Operation
from apps.operations.services.activity import (
    operation_title_parts,
    partly_failed,
    short_user_label,
)
from apps.operations.services.redeploy import NOTIFIED_OPTION

#: Operations whose end is notified: the long ones a user starts on a lab.
NOTIFIED_KINDS = (
    Operation.Kind.LAB_START,
    Operation.Kind.LAB_STOP,
    Operation.Kind.LAB_PAUSE,
    Operation.Kind.LAB_RESUME,
    Operation.Kind.LAB_FORCE_STOP,
    Operation.Kind.LAB_REDEPLOY,
    Operation.Kind.NODE_RESTART,
    Operation.Kind.NODE_STOP,
    Operation.Kind.NODE_START,
    Operation.Kind.CONFIG_EXTRACT,
)
#: Session key of the cursor: the end time up to which the user was told.
SESSION_KEY = "operations_notified_until"
#: Session key of the redeploys whose start the user was told (operation ids).
REDEPLOYS_KEY = "redeploys_notified"
#: Ends older than this are not told any more (a session left for days).
MAX_AGE = timedelta(hours=1)
#: Most ends told in one toast.
MAX_SHOWN = 5


def end_message(operation: Operation) -> tuple[str, str]:
    """Return the notification of the end of ``operation`` and its status.

    The extraction outcome of the title follows the verb: "dc: Configuration extraction:
    leaf1, spine1 done, no configuration from leaf1".
    """
    name = operation.lab.name if operation.lab_id else operation.lab_name
    title, outcome = operation_title_parts(operation)
    if operation.status == Operation.Status.SUCCEEDED:
        status = "warning" if partly_failed(operation) else "success"
        return f"{name}: {title} done{outcome}", status
    if operation.status == Operation.Status.CANCELLED:
        return f"{name}: {title} cancelled{outcome}", "error"
    detail = f": {operation.summary}" if operation.summary else ""
    return f"{name}: {title} failed{outcome}{detail}", "error"


def _cursor(session: SessionBase) -> datetime | None:
    """Return the cursor kept in ``session``, or None."""
    value = session.get(SESSION_KEY)
    return parse_datetime(value) if isinstance(value, str) else None


def ended_operations(session: SessionBase, user, open_lab_id: int | None = None) -> list:
    """Return the notified operations of ``user`` that ended since the last call, oldest first.

    The first call of a session only sets the cursor. Operations of ``open_lab_id`` (the lab
    page open in the browser, which notifies them itself) move the cursor but are not returned.
    """
    now = timezone.now()
    since = _cursor(session)
    if since is None:
        session[SESSION_KEY] = now.isoformat()
        return []
    since = max(since, now - MAX_AGE)
    ended = list(
        Operation.objects.filter(
            user=user, kind__in=NOTIFIED_KINDS, finished_at__gt=since, finished_at__lte=now
        )
        .select_related("lab")
        .order_by("finished_at")
    )
    if ended:
        session[SESSION_KEY] = ended[-1].finished_at.isoformat()
    return [operation for operation in ended if not open_lab_id or operation.lab_id != open_lab_id]


def started_redeploys(session: SessionBase, user, open_lab_id: int | None = None) -> list:
    """Return the Apply now in progress that ``user`` is notified of and was not told yet.

    Those of ``open_lab_id`` are marked as told but not returned: the lab page shows them.
    The session keeps the ids of the redeploys still in progress only, and is written only
    when a new one is found.
    """
    active = list(
        Operation.objects.filter(
            kind=Operation.Kind.LAB_REDEPLOY, status__in=Operation.ACTIVE_STATUSES
        )
        .select_related("lab", "user")
        .order_by("created_at")
    )
    told = set(session.get(REDEPLOYS_KEY) or [])
    started = [
        operation
        for operation in active
        if operation.pk not in told
        and user.pk in (operation.options or {}).get(NOTIFIED_OPTION, [])
    ]
    if started:
        active_ids = {operation.pk for operation in active}
        session[REDEPLOYS_KEY] = sorted((told & active_ids) | {op.pk for op in started})
    return [operation for operation in started if operation.lab_id != open_lab_id]


def start_message(operation: Operation) -> str:
    """Return the notification of an Apply now started by someone else on a shared lab."""
    name = operation.lab.name if operation.lab_id else operation.lab_name
    return (
        f"{short_user_label(operation.user)} is redeploying {name} to apply port forward"
        " changes: your sessions to its nodes are cut"
    )


def notification(
    operations: list[Operation], redeploys: list[Operation] | None = None
) -> tuple[str, str] | None:
    """Return the toast (message, status) telling the end of ``operations``, or None.

    ``redeploys`` (``started_redeploys``) come first; alone, the toast is a warning.
    """
    redeploys = redeploys or []
    if not operations and not redeploys:
        return None
    messages = [(start_message(operation), "warning") for operation in redeploys]
    messages += [end_message(operation) for operation in operations[-MAX_SHOWN:]]
    statuses = {status for _m, status in messages}
    status = next(s for s in ("error", "warning", "success") if s in statuses)
    text = ". ".join(message.rstrip(".") for message, _s in messages)
    hidden = len(operations) - min(len(operations), MAX_SHOWN)
    if hidden:
        text += f". {hidden} more in the Activity tab of the labs"
    return text, status
