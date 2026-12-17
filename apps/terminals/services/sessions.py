"""Life of a web terminal: open, type, resize, close, end, time out.

Only users with write access on the lab open one (``LabAccessMixin``); this module checks
what the lab and the node must be, the limits, and builds the ``terminal.session`` job. The
password goes into the job sealed (``SEALED_PASSWORD``), is opened only in the answer to the
daemon, and is removed from the job when the session ends: it never reaches the browser, a
log or the activity.
"""

import logging
import re
import shlex
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.catalog.models import Template
from apps.catalog.models.template import DEFAULT_CONSOLE_COMMANDS
from apps.core import crypto, events
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.labs.services.apply_now import VM_KINDS
from apps.labs.services.clab import CLAB_PREFIX
from apps.operations.models import Operation
from apps.operations.services.deploy_files import SEALED_PASSWORD
from apps.operations.services.labs import RESTARTABLE, deployed_name
from apps.operations.services.terminals import end_terminal, forget_password, queue_terminal
from apps.terminals.models import TerminalChunk, TerminalSession
from apps.terminals.services import wake

logger = logging.getLogger(__name__)

#: Most bytes of one input call (a paste is split by the page).
MAX_INPUT_BYTES = 8 * 1024
#: Most input waiting for the daemon, per session: over it, typing is refused (429) until the
#: node reads.
MAX_PENDING_INPUT = 64 * 1024
#: Bounds of the terminal size.
COLS = (10, 500)
ROWS = (4, 200)
#: A session no browser called for this long ends: the tab was closed (a page read waits 15 s
#: at most; a reload attaches again within a second, so no goodbye is sent on leaving a page).
BROWSER_GONE = timedelta(seconds=45)
#: A session the daemon did not take this long after it was opened ends.
PENDING_TIMEOUT = timedelta(seconds=60)
#: A closing session the daemon did not end this long after ends without it.
CLOSING_TIMEOUT = timedelta(seconds=30)
#: A session the daemon no longer lists in its polls for this long ends (a waiting poll lists it
#: every 5 s; a daemon cut off for a minute has lost it).
DAEMON_GONE = timedelta(seconds=60)
#: Output chunks of an ended session are kept this long, for the browser to read the end.
KEEP_ENDED_OUTPUT = timedelta(minutes=2)
#: Most output chunks kept per session (an echo is a chunk of one byte).
MAX_OUTPUT_CHUNKS = 4000
#: Operations that cut the terminals of their lab (all its nodes go away or restart).
DISRUPTING_KINDS = (
    Operation.Kind.LAB_STOP,
    Operation.Kind.LAB_PAUSE,
    Operation.Kind.LAB_FORCE_STOP,
    Operation.Kind.LAB_REDEPLOY,
    Operation.Kind.LAB_DELETE,
)
#: The SSH port of the nodes.
SSH_PORT = 22
#: Seconds the daemon gets to connect and sign in.
CONNECT_SECONDS = 30

#: A template login hint written ``user / password`` (the default templates).
_HINT = re.compile(r"^\s*(?P<user>[^\s/]+)\s*/\s*(?P<password>\S(?:.*\S)?)\s*$")


class TerminalRefused(Exception):
    """The terminal cannot open now; the message says why, for the user."""


class SessionEnded(Exception):
    """The session is over: no input accepted."""


class InputRefused(Exception):
    """The input cannot be taken now (too large, or the node does not read)."""


def node_login(node: Node) -> tuple[str, str]:
    """Return the login of ``node``: its own credentials, else its template's.

    A template without credentials but with a hint written ``user / password`` (the default
    templates ship so) gives that login. ``("", "")`` when none is known.
    """
    if node.credentials_username:
        return node.credentials_username, node.credentials_password
    template = node.template
    if template.credentials_username:
        return template.credentials_username, template.credentials_password
    match = _HINT.match(template.credentials_hint or "")
    if match:
        return match["user"], match["password"]
    return "", ""


def method_of(node: Node) -> str:
    """Return how the daemon reaches ``node``: a shell in its container for an app, else SSH."""
    return TerminalSession.Method.EXEC if node.is_app else TerminalSession.Method.SSH


def console_command(node: Node) -> list[str]:
    """Return the CLI the Console of a native ``node`` runs, as words: its template's console
    command, else the default of its kind; ``[]`` when there is none."""
    text = node.template.console_command or DEFAULT_CONSOLE_COMMANDS.get(node.template.kind, "")
    try:
        return shlex.split(text)
    except ValueError:
        return []


def console_method(node: Node) -> str:
    """Return how the Console of ``node`` runs: the serial console of a
    VM-based kind (vrnetlab), the CLI of a native kind in its container, or ``""``: an app or a
    linux node has none (its Terminal is a shell in the container)."""
    kind = node.template.kind
    if node.is_app or kind == Template.Kind.LINUX:
        return ""
    if kind in VM_KINDS:
        return TerminalSession.Method.CONSOLE
    return TerminalSession.Method.CLI if console_command(node) else ""


def live_sessions():
    """Return the sessions that are not over."""
    return TerminalSession.objects.filter(status__in=TerminalSession.LIVE_STATUSES)


def node_blocker(lab: Lab, node: Node, *, console: bool = False) -> str:
    """Return why no terminal (``console``: no Console) can open on ``node`` now, whoever
    asks, or ``""``.

    The lab must run (running or degraded) on an online host, the node run; SSH needs the
    management network and a login (the Console needs neither: it works while the node boots
    or when its management interface is broken). The buttons show it as their tooltip.
    """
    if console and not console_method(node):
        return f"{node.name} has no console: {node.template.kind} is reached with its Terminal."
    if settings.TERMINAL_PER_USER <= 0:
        return "Web terminals are turned off on this NetStudio."
    if lab.state not in RESTARTABLE:
        return f"{lab.name} is not running: start it first."
    if lab.host.status != Host.Status.ONLINE:
        return f"Host {lab.host.name} is {lab.host.get_status_display().lower()}."
    if node.runtime_state != Node.RuntimeState.RUNNING:
        return f"{node.name} is not running."
    if not console and method_of(node) == TerminalSession.Method.SSH:
        if not node.mgmt_on:
            return f"{node.name} is not on the management network: the host cannot reach its SSH."
        if not node_login(node)[0]:
            return (
                f"No login is known for {node.name}: set the credentials of the node or of its "
                "template."
            )
    return ""


def open_blocker(lab: Lab, node: Node, user, *, console: bool = False) -> str:
    """Return why a terminal (``console``: the Console) on ``node`` cannot open now for
    ``user``, or ``""``: the node (``node_blocker``), the one session of a serial console, then
    the limits per user and per host (a Console counts as a terminal)."""
    blocker = node_blocker(lab, node, console=console)
    if blocker:
        return blocker
    if console and console_method(node) == TerminalSession.Method.CONSOLE:
        holder = (
            live_sessions()
            .filter(node=node, method=TerminalSession.Method.CONSOLE)
            .select_related("user")
            .first()
        )
        if holder is not None:
            if holder.status == TerminalSession.Status.CLOSING:
                return f"The console of {node.name} is closing: try again in a few seconds."
            if holder.user_id == user.pk:
                return f"You already have the console of {node.name} open: one session at a time."
            name = holder.user.get_full_name() or holder.user.get_username()
            return f"The console of {node.name} is used by {name}: one session at a time."
    terminals = live_sessions().exclude(method=TerminalSession.Method.CAPTURE)
    if terminals.filter(user=user).count() >= settings.TERMINAL_PER_USER:
        return (
            f"You have {settings.TERMINAL_PER_USER} terminals open, the most at once: close one "
            "first."
        )
    if (
        settings.TERMINAL_PER_HOST > 0
        and terminals.filter(host=lab.host).count() >= settings.TERMINAL_PER_HOST
    ):
        return f"{lab.host.name} runs {settings.TERMINAL_PER_HOST} terminals, the most at once."
    return ""


def clamp_size(cols, rows) -> tuple[int, int]:
    """Return ``cols`` and ``rows`` as numbers within the bounds (80 x 24 when not numbers)."""

    def bound(value, low, high, default):
        try:
            value = int(value)
        except TypeError, ValueError, OverflowError:
            return default
        return min(max(value, low), high)

    return bound(cols, *COLS, 80), bound(rows, *ROWS, 24)


def _known_host_key(node: Node) -> str:
    """Return the host key of the last SSH session of the current container of ``node``."""
    if not node.container_id:
        return ""
    return (
        TerminalSession.objects.filter(node=node, container_id=node.container_id)
        .exclude(host_key="")
        .order_by("-created_at")
        .values_list("host_key", flat=True)
        .first()
        or ""
    )


def open_session(
    lab: Lab, node: Node, user, cols=80, rows=24, *, console: bool = False
) -> TerminalSession:
    """Open a terminal (``console``: the Console) on ``node`` for ``user``: the session, its
    operation and its job.

    Raise ``TerminalRefused`` with the reason when it cannot open now.
    """
    cols, rows = clamp_size(cols, rows)
    method = (
        (console_method(node) or TerminalSession.Method.CONSOLE) if console else method_of(node)
    )
    username, password = node_login(node) if method == TerminalSession.Method.SSH else ("", "")
    command = console_command(node) if method == TerminalSession.Method.CLI else []
    address = node.mgmt_ipv4 or ""
    container = f"{CLAB_PREFIX}-{deployed_name(lab)}-{node.name}"
    if method == TerminalSession.Method.SSH:
        target = f"{username}@{address or container}:{SSH_PORT}"
    elif method == TerminalSession.Method.CONSOLE:
        target = f"serial console of {container}"
    elif method == TerminalSession.Method.CLI:
        target = f"{' '.join(command)} in container {container}"
    else:
        target = f"container {container}"
    now = timezone.now()
    with transaction.atomic():
        # One open at a time per host: the limits are counted under its lock.
        Host.objects.select_for_update().get(pk=lab.host_id)
        blocker = open_blocker(lab, node, user, console=console)
        if blocker:
            raise TerminalRefused(blocker)
        session = TerminalSession.objects.create(
            lab=lab,
            node=node,
            host=lab.host,
            user=user,
            method=method,
            target=target,
            container_id=node.container_id,
            cols=cols,
            rows=rows,
            browser_seen_at=now,
            last_input_at=now,
        )
        payload = {
            "session_id": session.pk,
            "method": method,
            "lab": deployed_name(lab),
            "node": node.name,
            "kind": node.template.kind,
            "container": container,
            "container_id": node.container_id,
            "address": address,
            "port": SSH_PORT if method == TerminalSession.Method.SSH else 0,
            "username": username,
            "known_host_key": _known_host_key(node) if method == TerminalSession.Method.SSH else "",
            "cols": cols,
            "rows": rows,
            "max_seconds": settings.TERMINAL_MAX_MINUTES * 60 + 60,
            "connect_seconds": CONNECT_SECONDS,
        }
        if command:
            payload["command"] = command
        if password:
            payload[SEALED_PASSWORD] = crypto.encrypt(password)
        operation = queue_terminal(
            lab, user, payload, {"node": node.name, "session": session.pk, "method": method}
        )
        opened_by = user.get_username()
        what = "Console" if console else "Terminal"
        operation.append_log([f"{what} opened by {opened_by} on {node.name} ({target})."])
        session.operation = operation
        session.save(update_fields=["operation", "updated_at"])
        events.record(
            "terminal.opened",
            f"Node {node.name}, lab {lab.name}",
            user=user,
            changes=[("Method", "", session.get_method_display())],
        )
    logger.info("Terminal %s opened by user %s on node %s", session.pk, user.pk, node.pk)
    return session


def touch_browser(session: TerminalSession) -> None:
    """Record a call of the browser (at most one write every 5 s)."""
    now = timezone.now()
    if now - session.browser_seen_at > timedelta(seconds=5):
        TerminalSession.objects.filter(pk=session.pk).update(browser_seen_at=now)
        session.browser_seen_at = now


def add_input(session: TerminalSession, data: bytes) -> None:
    """Queue keystrokes for the daemon. ``SessionEnded``, ``InputRefused`` when not taken."""
    if not data:
        return
    if len(data) > MAX_INPUT_BYTES:
        raise InputRefused(f"At most {MAX_INPUT_BYTES} bytes at once.")
    now = timezone.now()
    with transaction.atomic():
        locked = TerminalSession.objects.select_for_update().get(pk=session.pk)
        if locked.status not in TerminalSession.TYPING_STATUSES:
            raise SessionEnded(locked.end_reason or "The session is over.")
        pending = (
            locked.chunks.filter(
                direction=TerminalChunk.Direction.INPUT, seq__gt=locked.input_acked
            ).aggregate(total=Sum("size"))["total"]
            or 0
        )
        if pending + len(data) > MAX_PENDING_INPUT:
            raise InputRefused("The node does not read what is typed: wait a moment.")
        locked.input_seq += 1
        TerminalChunk.objects.create(
            session=locked,
            direction=TerminalChunk.Direction.INPUT,
            seq=locked.input_seq,
            data=data,
            size=len(data),
        )
        locked.bytes_in += len(data)
        locked.last_input_at = locked.browser_seen_at = now
        fields = ["input_seq", "bytes_in", "last_input_at", "browser_seen_at", "updated_at"]
        locked.save(update_fields=fields)
        wake.notify(wake.host_channel(locked.host_id))


def resize(session: TerminalSession, cols, rows) -> None:
    """Set the terminal size the browser shows; the daemon applies it at its next poll."""
    cols, rows = clamp_size(cols, rows)
    if (cols, rows) == (session.cols, session.rows):
        return
    with transaction.atomic():
        updated = TerminalSession.objects.filter(
            pk=session.pk, status__in=TerminalSession.TYPING_STATUSES
        ).update(cols=cols, rows=rows, browser_seen_at=timezone.now())
        if updated:
            wake.notify(wake.host_channel(session.host_id))
    session.cols, session.rows = cols, rows


def request_close(session: TerminalSession, reason: str) -> None:
    """End ``session`` with ``reason``: at once when no daemon runs it yet, else through the
    daemon (``closing``: its next poll tells it), which ends the job."""
    now = timezone.now()
    with transaction.atomic():
        locked = TerminalSession.objects.select_for_update().get(pk=session.pk)
        if locked.status == TerminalSession.Status.PENDING:
            end_session(locked, reason)
        elif locked.status in (TerminalSession.Status.CONNECTING, TerminalSession.Status.OPEN):
            locked.status = TerminalSession.Status.CLOSING
            locked.end_reason = reason[:300]
            locked.closing_at = now
            locked.save(update_fields=["status", "end_reason", "closing_at", "updated_at"])
            wake.notify(wake.host_channel(locked.host_id), wake.session_channel(locked.pk))
    session.refresh_from_db()


def _duration(session: TerminalSession, now) -> str:
    """Return how long ``session`` was open, in words."""
    start = session.opened_at or session.created_at
    seconds = int((now - start).total_seconds())
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d}"


def end_session(
    session: TerminalSession, reason: str, *, failed: bool = False, from_job: bool = False
) -> None:
    """End ``session`` (idempotent): ``ended``, the input dropped, the audit written.

    The reason given first wins (a close asked by the user stays "closed by the user" when the
    daemon then says the connection was cut). ``from_job``: called by the result of its job,
    which then ends the operation itself; otherwise the operation ends here.
    """
    now = timezone.now()
    with transaction.atomic():
        locked = TerminalSession.objects.select_for_update().get(pk=session.pk)
        if locked.status == TerminalSession.Status.ENDED:
            return
        reason = (locked.end_reason or reason or "ended")[:300]
        locked.status = TerminalSession.Status.ENDED
        locked.end_reason = reason
        locked.ended_at = now
        locked.save(update_fields=["status", "end_reason", "ended_at", "updated_at"])
        locked.chunks.filter(direction=TerminalChunk.Direction.INPUT).delete()
        summary = reason if failed else f"{_duration(locked, now)}, {reason}"
        operation = locked.operation
        if operation is not None:
            what = "Console" if locked.is_console else "Terminal"
            if locked.is_capture:
                line = (
                    f"Capture on {locked.capture_label} ended after {_duration(locked, now)}: "
                    f"{reason} ({locked.packets or 0} packets, pcap {locked.pcap_size} B)."
                )
            else:
                line = (
                    f"{what} on {locked.node.name} ended after {_duration(locked, now)}: "
                    f"{reason} (typed {locked.bytes_in} B, output {locked.bytes_out} B)."
                )
            operation.append_log([line])
            if from_job:
                Operation.objects.filter(pk=operation.pk).update(summary=summary[:500])
            else:
                end_terminal(operation, summary, failed=failed)
            forget_password(operation)
        wake.notify(wake.session_channel(locked.pk))
    session.refresh_from_db()
    logger.info("Terminal %s ended: %s", session.pk, reason)


def _minutes(count: int) -> str:
    """Return ``count`` minutes in words: ``4 hours``, ``90 minutes``."""
    if count % 60 == 0:
        hours = count // 60
        return f"{hours} hour{'s' if hours > 1 else ''}"
    return f"{count} minutes"


def timeout_reason(session: TerminalSession, now) -> str:
    """Return why ``session`` must end now (a limit reached), or ``""``.

    A capture has its own longest time and neither an idle time nor the
    browser rule: it goes on without its dialog, the link panel opens it again.
    """
    if session.is_capture:
        if now - session.created_at > timedelta(minutes=settings.CAPTURE_MAX_MINUTES):
            return f"ran {settings.CAPTURE_MAX_MINUTES} minutes, the longest a capture runs"
        return ""
    idle = timedelta(minutes=settings.TERMINAL_IDLE_MINUTES)
    longest = timedelta(minutes=settings.TERMINAL_MAX_MINUTES)
    if settings.TERMINAL_IDLE_MINUTES > 0 and now - session.last_input_at > idle:
        return f"idle for {settings.TERMINAL_IDLE_MINUTES} minutes"
    if settings.TERMINAL_MAX_MINUTES > 0 and now - session.created_at > longest:
        longest_text = _minutes(settings.TERMINAL_MAX_MINUTES)
        return f"open for {longest_text}, the longest a terminal stays open"
    if now - session.browser_seen_at > BROWSER_GONE:
        return "the browser left"
    return ""


def disrupting_operations(lab_ids) -> dict[int, list[tuple[str, str]]]:
    """Return, per lab, the ``(kind, node)`` of its active operations that cut its terminals:
    a stop, pause, force stop, Apply now or delete of the lab, a restart or stop of one node."""
    found: dict[int, list[tuple[str, str]]] = {}
    rows = Operation.objects.filter(
        lab_id__in=set(lab_ids),
        status__in=Operation.ACTIVE_STATUSES,
        kind__in=(*DISRUPTING_KINDS, Operation.Kind.NODE_RESTART, Operation.Kind.NODE_STOP),
    ).values_list("lab_id", "kind", "options")
    for lab_id, kind, options in rows:
        found.setdefault(lab_id, []).append((kind, (options or {}).get("node", "")))
    return found


def disruption_reason(session: TerminalSession, operations: list[tuple[str, str]]) -> str:
    """Return why ``session`` must end because of its lab or node, or ``""``: the lab no longer
    runs, the node no longer runs, or an operation cuts it (``operations`` of its lab)."""
    lab, node = session.lab, session.node
    if lab.state not in RESTARTABLE:
        return f"{lab.name} is {lab.get_state_display().lower()}"
    if node.runtime_state != Node.RuntimeState.RUNNING:
        return f"{node.name} is {node.get_runtime_state_display().lower()}"
    for kind, name in operations:
        if kind in DISRUPTING_KINDS:
            return f"{lab.name}: {Operation.Kind(kind).label.lower()} started"
        if name == node.name:
            doing = "stopping" if kind == Operation.Kind.NODE_STOP else "restarting"
            return f"{node.name} is {doing}"
    return ""


def enforce_limits(session: TerminalSession, now=None, operations=None) -> None:
    """Close ``session`` when a limit is reached or its lab or node stops (``operations``: the
    disrupting operations of its lab, read when None); end it when NetStudio cannot wait for
    the daemon any more (never taken, closing too long, no longer listed by the daemon)."""
    now = now or timezone.now()
    if not session.is_live:
        return
    if session.status != TerminalSession.Status.CLOSING:
        if operations is None:
            operations = disrupting_operations([session.lab_id]).get(session.lab_id, [])
        if reason := disruption_reason(session, operations):
            request_close(session, reason)
            return
    if session.status == TerminalSession.Status.PENDING:
        if now - session.created_at > PENDING_TIMEOUT:
            end_session(
                session,
                f"the daemon of {session.host.name} did not take the terminal within a minute",
                failed=True,
            )
        elif reason := timeout_reason(session, now):
            request_close(session, reason)
        return
    if session.status == TerminalSession.Status.CLOSING:
        if session.closing_at and now - session.closing_at > CLOSING_TIMEOUT:
            end_session(session, session.end_reason or "closed")
        return
    seen = session.daemon_seen_at or session.created_at
    if now - seen > DAEMON_GONE:
        end_session(session, f"the daemon of {session.host.name} no longer runs the terminal")
        return
    if reason := timeout_reason(session, now):
        request_close(session, reason)


def sweep_sessions(now=None) -> int:
    """Apply the limits to every live session; drop the output of the ones over for a while.

    Called every 30 s with the host liveness: the polls apply them too, this catches
    the sessions nobody polls. Returns the number of sessions it ended or closed.
    """
    now = now or timezone.now()
    changed = 0
    sessions = list(live_sessions().select_related("host", "node", "lab"))
    operations = disrupting_operations(session.lab_id for session in sessions)
    for session in sessions:
        before = session.status
        enforce_limits(session, now, operations.get(session.lab_id, []))
        changed += session.status != before
    TerminalChunk.objects.filter(
        session__status=TerminalSession.Status.ENDED,
        session__ended_at__lt=now - KEEP_ENDED_OUTPUT,
    ).delete()
    # The rows of old sessions; their operation stays in the activity (the audit).
    if settings.TERMINAL_RETENTION_DAYS > 0:
        TerminalSession.objects.filter(
            status=TerminalSession.Status.ENDED,
            ended_at__lt=now - timedelta(days=settings.TERMINAL_RETENTION_DAYS),
        ).delete()
    return changed
