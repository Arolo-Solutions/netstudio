"""The relay of the web terminals: daemon poll and output, browser output.

The daemon of a host runs every terminal of the host on one long-poll (``daemon_poll``: input,
size, close of the sessions it lists) and one output call (``daemon_output``): its threads on
the server do not grow with the number of terminals. The browser reads the output of its
session by long-poll (``read_output``). The waiting daemon polls and browser reads share the pool
of long waits of the MCP server (``wait_slot``): over it they answer at once with ``busy``, and
the daemon or the page polls again a second later.
"""

import base64
import time
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.api.services.waits import wait_slot
from apps.hosts.models import Host
from apps.operations.models import Job
from apps.terminals.models import TerminalChunk, TerminalSession
from apps.terminals.services import wake
from apps.terminals.services.sessions import (
    MAX_OUTPUT_CHUNKS,
    disrupting_operations,
    enforce_limits,
    live_sessions,
)

#: Longest wait of the daemon poll and of the browser output read, in seconds.
DAEMON_MAX_WAIT = 20
BROWSER_MAX_WAIT = 15
#: Most bytes of input given to the daemon per session per poll, and of output per read.
MAX_INPUT_PER_POLL = 64 * 1024
MAX_OUTPUT_PER_READ = 64 * 1024
#: Most bytes of one output chunk the daemon posts.
MAX_OUTPUT_CHUNK = 64 * 1024
#: ``daemon_seen_at`` is written at most this often.
SEEN_EVERY = timedelta(seconds=5)
#: Input handed to the daemon and not acknowledged yet is not news again before this long: an
#: daemon whose node does not read polls again at once, it must not spin on the same chunks.
REGIVE = timedelta(seconds=1)
#: The reason given to the daemon for a session NetStudio does not know (or not for it).
GONE = "the session is over"

#: The label and badge class of each status, shown in the bar of the terminal.
STATES = {
    TerminalSession.Status.PENDING: ("Waiting for the daemon", "badge--gray"),
    TerminalSession.Status.CONNECTING: ("Connecting", "badge--amber"),
    TerminalSession.Status.OPEN: ("Connected", "badge--green"),
    TerminalSession.Status.CLOSING: ("Closing", "badge--amber"),
    TerminalSession.Status.ENDED: ("Ended", "badge--rose"),
}


def state_badge(status: str) -> tuple[str, str]:
    """Return ``(label, badge class)`` of a session ``status`` for the bar of the terminal."""
    return STATES.get(status, STATES[TerminalSession.Status.CONNECTING])


@dataclass(frozen=True)
class PollItem:
    """One session the daemon lists in its poll."""

    id: int
    input_seq: int
    cols: int
    rows: int


@dataclass(frozen=True)
class OutputItem:
    """The output and state of one session the daemon posts."""

    id: int
    seq: int = 0
    data: bytes = b""
    state: str = ""
    host_key: str = ""
    host_key_changed: bool = False


def _closing(session: TerminalSession) -> bool:
    """True when the daemon must end ``session``."""
    return session.status in (TerminalSession.Status.CLOSING, TerminalSession.Status.ENDED)


def _poll_once(host: Host, items: dict[int, PollItem]) -> dict:
    """Return the news of the sessions the daemon lists, and the ones it should list."""
    now = timezone.now()
    live = {
        session.pk: session
        for session in live_sessions().filter(host=host).select_related("host", "node", "lab")
    }
    operations = disrupting_operations(session.lab_id for session in live.values())
    news = []
    for session_id, item in items.items():
        if session_id not in live:
            news.append(
                {
                    "id": session_id,
                    "input": [],
                    "cols": item.cols,
                    "rows": item.rows,
                    "close": True,
                    "reason": GONE,
                }
            )
    listed = [session_id for session_id in items if session_id in live]
    stale = [
        pk for pk in listed if (live[pk].daemon_seen_at or now - 2 * SEEN_EVERY) < now - SEEN_EVERY
    ]
    if stale:
        TerminalSession.objects.filter(pk__in=stale).update(daemon_seen_at=now)
    TerminalSession.objects.filter(pk__in=listed, status=TerminalSession.Status.PENDING).update(
        status=TerminalSession.Status.CONNECTING
    )
    for pk in listed:
        session, item = live[pk], items[pk]
        if pk in stale:
            session.daemon_seen_at = now
        if session.status == TerminalSession.Status.PENDING:
            session.status = TerminalSession.Status.CONNECTING
        acked = min(item.input_seq, session.input_seq)
        if acked > session.input_acked:
            session.chunks.filter(direction=TerminalChunk.Direction.INPUT, seq__lte=acked).delete()
            TerminalSession.objects.filter(pk=pk).update(input_acked=acked)
            session.input_acked = acked
        enforce_limits(session, now, operations.get(session.lab_id, []))
        entry = {
            "id": pk,
            "input": [],
            "cols": session.cols,
            "rows": session.rows,
            "close": _closing(session),
        }
        if entry["close"]:
            entry["reason"] = session.end_reason or GONE
        else:
            size = 0
            chunks = session.chunks.filter(
                direction=TerminalChunk.Direction.INPUT, seq__gt=item.input_seq
            ).order_by("seq")
            for chunk in chunks:
                if entry["input"] and size + chunk.size > MAX_INPUT_PER_POLL:
                    break
                entry["input"].append(
                    {"seq": chunk.seq, "data": base64.b64encode(bytes(chunk.data)).decode()}
                )
                size += chunk.size
        resized = (session.cols, session.rows) != (item.cols, item.rows)
        # Input is news when it was not handed out yet, or was handed out a while ago and the
        # daemon still did not take it (a node that does not read: no spin on the same chunks).
        last = entry["input"][-1]["seq"] if entry["input"] else 0
        fresh = last > session.input_given_seq or (
            last and (session.input_given_at is None or now - session.input_given_at > REGIVE)
        )
        if fresh:
            TerminalSession.objects.filter(pk=pk).update(
                input_given_seq=max(last, session.input_given_seq), input_given_at=now
            )
        if fresh or entry["close"] or resized:
            news.append(entry)
    # Sessions the daemon claimed and does not list yet: it polls again once it runs them.
    waiting = {pk: session for pk, session in live.items() if pk not in items}
    held = set(
        Job.objects.filter(
            operation__terminal_session__in=list(waiting), status__in=Job.HELD_STATUSES
        ).values_list("operation__terminal_session", flat=True)
    )
    unlisted = sorted(pk for pk in held if waiting[pk].daemon_seen_at is None)
    for session in waiting.values():
        enforce_limits(session, now, operations.get(session.lab_id, []))
    answer = {"sessions": news}
    if unlisted:
        answer["unlisted"] = unlisted
    return answer


def daemon_poll(host: Host, items: list[PollItem], wait: float) -> dict:
    """Answer the terminal poll of the daemon of ``host``: at once when a session it lists has
    input, a new size or must close (or one it should list), else after ``wait`` seconds."""
    by_id = {item.id: item for item in items}
    answer = _poll_once(host, by_id)
    wait = max(0.0, min(wait, DAEMON_MAX_WAIT))
    if answer["sessions"] or answer.get("unlisted") or wait <= 0:
        return answer
    deadline = time.monotonic() + wait
    # One waiting poll per host, in the pool of long waits shared with the MCP waits and the
    # browser reads; over it the poll answers at once with ``busy`` and the daemon waits a second.
    with wait_slot(host.pk, prefix="terminal-daemon", per_user=1) as allowed:
        if not allowed:
            return {**answer, "busy": True}
        with wake.listening(wake.host_channel(host.pk)) as waiter:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return answer
                waiter.wait(remaining)
                answer = _poll_once(host, by_id)
                if answer["sessions"] or answer.get("unlisted"):
                    return answer


def _prune_output(session: TerminalSession) -> None:
    """Drop the oldest output of ``session`` beyond the kept bytes or chunks (to three
    quarters of them, so that it does not run at every chunk)."""
    kept = settings.TERMINAL_OUTPUT_KEPT_KB * 1024
    count = session.output_seq - session.output_first_seq + 1
    if session.output_kept_bytes <= kept and count <= MAX_OUTPUT_CHUNKS:
        return
    target_bytes, target_count = kept * 3 // 4, MAX_OUTPUT_CHUNKS * 3 // 4
    total, chunks, first = 0, 0, session.output_seq + 1
    rows = session.chunks.filter(direction=TerminalChunk.Direction.OUTPUT).order_by("-seq")
    for seq, size in rows.values_list("seq", "size"):
        if total + size > target_bytes or chunks + 1 > target_count:
            break
        total, chunks, first = total + size, chunks + 1, seq
    session.chunks.filter(direction=TerminalChunk.Direction.OUTPUT, seq__lt=first).delete()
    session.output_first_seq, session.output_kept_bytes = first, total


def daemon_output(host: Host, items: list[OutputItem]) -> dict:
    """Store the output and state the daemon of ``host`` posts; answer each session with the
    last chunk stored and whether it must close."""
    acks = []
    now = timezone.now()
    for item in items:
        with transaction.atomic():
            session = (
                TerminalSession.objects.select_for_update().filter(pk=item.id, host=host).first()
            )
            if session is None:
                acks.append({"id": item.id, "seq": item.seq, "close": True, "reason": GONE})
                continue
            fields = ["updated_at"]
            if item.state == "open" and session.status in (
                TerminalSession.Status.PENDING,
                TerminalSession.Status.CONNECTING,
            ):
                session.status = TerminalSession.Status.OPEN
                session.opened_at = now
                session.daemon_seen_at = now
                session.host_key = item.host_key[:100]
                session.host_key_changed = item.host_key_changed
                fields += ["status", "opened_at", "daemon_seen_at", "host_key", "host_key_changed"]
            if (
                item.seq > session.output_seq
                and item.data
                and session.status != TerminalSession.Status.ENDED
            ):
                TerminalChunk.objects.create(
                    session=session,
                    direction=TerminalChunk.Direction.OUTPUT,
                    seq=item.seq,
                    data=item.data,
                    size=len(item.data),
                )
                if session.output_seq == 0:
                    session.output_first_seq = item.seq
                session.output_seq = item.seq
                session.bytes_out += len(item.data)
                session.output_kept_bytes += len(item.data)
                _prune_output(session)
                fields += ["output_seq", "output_first_seq", "bytes_out", "output_kept_bytes"]
                if session.is_console:
                    # Watching a boot is using the Console: its output counts as activity for
                    # the idle timeout, which otherwise counts the keystrokes only.
                    session.last_input_at = now
                    fields.append("last_input_at")
            session.save(update_fields=fields)
            wake.notify(wake.session_channel(session.pk))
            ack = {"id": session.pk, "seq": session.output_seq, "close": _closing(session)}
            if ack["close"]:
                ack["reason"] = session.end_reason or GONE
            acks.append(ack)
    return {"sessions": acks}


def _read_once(session: TerminalSession, after: int) -> dict:
    """Return the output of ``session`` after chunk ``after`` (64 KB at most) and its state."""
    session.refresh_from_db()
    chunks, size, last = [], 0, after
    rows = session.chunks.filter(direction=TerminalChunk.Direction.OUTPUT, seq__gt=after)
    for seq, data, chunk_size in rows.order_by("seq").values_list("seq", "data", "size"):
        if chunks and size + chunk_size > MAX_OUTPUT_PER_READ:
            break
        chunks.append(base64.b64encode(bytes(data)).decode())
        size += chunk_size
        last = seq
    label, badge = state_badge(session.status)
    answer = {
        "status": session.status,
        "state_label": label,
        "badge": badge,
        "seq": last,
        "chunks": chunks,
        "skipped": bool(chunks) and after + 1 < session.output_first_seq,
        "host_key": session.host_key,
        "host_key_changed": session.host_key_changed,
    }
    if session.status in (TerminalSession.Status.CLOSING, TerminalSession.Status.ENDED):
        answer["reason"] = session.end_reason
    if session.is_capture:
        # The end of a capture: tcpdump's count and whether its pcap can be downloaded.
        answer["packets"] = session.packets
        answer["pcap"] = bool(session.pcap)
        answer["pcap_error"] = session.pcap_error
    return answer


def read_output(session: TerminalSession, after: int, known: str, wait: float) -> dict:
    """Answer the output read of the browser: at once when there is output after ``after``
    or the status is not ``known`` any more, else after ``wait`` seconds (15 at most).

    The waits at once are capped per user and for the server (``TERMINAL_WAITS_*``): over a
    cap the read answers at once with ``busy``, and the page reads again a second later.
    """
    answer = _read_once(session, after)
    wait = max(0.0, min(wait, BROWSER_MAX_WAIT))
    if answer["chunks"] or answer["status"] != known or wait <= 0 or not session.is_live:
        return answer
    deadline = time.monotonic() + wait
    with wait_slot(
        session.user_id, prefix="terminal-wait", per_user=settings.TERMINAL_WAITS_PER_USER
    ) as allowed:
        if not allowed:
            return {**answer, "busy": True}
        with wake.listening(wake.session_channel(session.pk)) as waiter:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return answer
                waiter.wait(remaining)
                enforce_limits(session)
                answer = _read_once(session, after)
                if answer["chunks"] or answer["status"] != known:
                    return answer
