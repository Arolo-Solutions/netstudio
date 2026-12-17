"""Packet captures on a link end.

A capture is a read-only terminal session (method ``capture``): the daemon runs tcpdump in the
network namespace of the container, its lines go through the terminal relay, and at the end it
uploads the pcap (``PUT /daemon/v1/terminals/<id>/pcap``), kept ``CAPTURE_KEEP_DAYS`` and
downloadable by every user who can see the lab. Starting one needs write access.
"""

import logging
import re
import secrets
from datetime import timedelta
from tempfile import SpooledTemporaryFile

from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.core import events
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.labs.services.clab import CLAB_PREFIX
from apps.operations.services.labs import RESTARTABLE, deployed_name
from apps.operations.services.terminals import queue_terminal
from apps.terminals.models import TerminalSession
from apps.terminals.services.sessions import CONNECT_SECONDS, TerminalRefused, live_sessions
from apps.terminals.storage import capture_storage

logger = logging.getLogger(__name__)

#: Longest tcpdump filter.
MAX_FILTER = 500
#: What a filter may hold: printable ASCII (tcpdump syntax), no control character.
_FILTER = re.compile(r"^[\x20-\x7e]*\Z")
#: Bytes read at once from the upload of a pcap.
_UPLOAD_CHUNK = 1 << 20
#: A Linux interface name, as the daemon checks it (IFNAMSIZ): no "/", not an option.
_INTERFACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,14}\Z")
#: Bytes over ``CAPTURE_MAX_MB`` an upload may hold: the daemon cuts the pcap at the last whole
#: packet within the limit, so only rounding is left.
_UPLOAD_MARGIN = 64 << 10
#: How long after its end a capture still takes its pcap (the daemon sends it after it stops
#: tcpdump, and retries).
LATE_PCAP = timedelta(minutes=10)


class PcapRefused(Exception):
    """The pcap upload of the daemon is refused; ``status`` is the HTTP answer."""

    def __init__(self, status: int, message: str) -> None:
        """Keep the status with the message."""
        super().__init__(message)
        self.status = status


def link_interfaces(node: Node) -> set[str]:
    """Return the interfaces of ``node`` that are an end of one of its links."""
    names = set(node.links_a.values_list("a_interface", flat=True))
    return names | set(node.links_b.values_list("b_interface", flat=True))


def live_captures():
    """Return the captures that are not over."""
    return live_sessions().filter(method=TerminalSession.Method.CAPTURE)


def capture_blocker(lab: Lab, node: Node) -> str:
    """Return why no capture can start on an end of ``node`` now, whoever asks, or ``""``.

    The same rules as the Terminal button: the lab running or degraded, its host online, the
    node running. The Capture buttons show it as their tooltip.
    """
    if settings.CAPTURE_PER_USER <= 0:
        return "Packet captures are turned off on this NetStudio."
    if lab.state not in RESTARTABLE:
        return f"{lab.name} is not running: start it first."
    if lab.host.status != Host.Status.ONLINE:
        return f"Host {lab.host.name} is {lab.host.get_status_display().lower()}."
    if node.runtime_state != Node.RuntimeState.RUNNING:
        return f"{node.name} is not running."
    return ""


def clean_filter(text: str) -> str:
    """Return the tcpdump filter ``text`` trimmed; ``TerminalRefused`` when it cannot be one."""
    text = (text or "").strip()
    if len(text) > MAX_FILTER:
        raise TerminalRefused(f"The filter must hold at most {MAX_FILTER} characters.")
    if not _FILTER.match(text):
        raise TerminalRefused("The filter must be plain text (tcpdump syntax: icmp, tcp port 179).")
    return text


def open_capture(lab: Lab, node: Node, interface: str, text_filter: str, user) -> TerminalSession:
    """Start a capture on ``interface`` of ``node`` for ``user``: the session, its operation
    (the audit) and its job. ``TerminalRefused`` with the reason when it cannot start now."""
    text_filter = clean_filter(text_filter)
    if not _INTERFACE.match(interface or ""):
        raise TerminalRefused(
            f"{interface} cannot be captured: the daemon reaches Linux interface names of at most "
            "15 characters, letters, digits and . _ : @ - (no /)."
        )
    if interface not in link_interfaces(node):
        raise TerminalRefused(f"{interface} is not a link end of {node.name}.")
    container = f"{CLAB_PREFIX}-{deployed_name(lab)}-{node.name}"
    with transaction.atomic():
        # The limits are counted under the lock of the host, as for the terminals.
        Host.objects.select_for_update().get(pk=lab.host_id)
        blocker = capture_blocker(lab, node)
        if blocker:
            raise TerminalRefused(blocker)
        if live_captures().filter(user=user).count() >= settings.CAPTURE_PER_USER:
            raise TerminalRefused(
                f"You run {settings.CAPTURE_PER_USER} captures, the most at once: stop one first."
            )
        if (
            settings.CAPTURE_PER_HOST > 0
            and live_captures().filter(host=lab.host).count() >= settings.CAPTURE_PER_HOST
        ):
            raise TerminalRefused(
                f"{lab.host.name} runs {settings.CAPTURE_PER_HOST} captures, the most at once."
            )
        now = timezone.now()
        session = TerminalSession.objects.create(
            lab=lab,
            node=node,
            host=lab.host,
            user=user,
            method=TerminalSession.Method.CAPTURE,
            target=f"{node.name} {interface}" + (f", filter {text_filter}" if text_filter else ""),
            container_id=node.container_id,
            capture_interface=interface,
            capture_filter=text_filter,
            cols=120,
            rows=30,
            browser_seen_at=now,
            last_input_at=now,
        )
        payload = {
            "session_id": session.pk,
            "method": TerminalSession.Method.CAPTURE,
            "lab": deployed_name(lab),
            "node": node.name,
            "kind": node.template.kind,
            "container": container,
            "container_id": node.container_id,
            "interface": interface,
            "filter": text_filter,
            "max_bytes": settings.CAPTURE_MAX_MB << 20,
            "max_seconds": settings.CAPTURE_MAX_MINUTES * 60 + 60,
            "connect_seconds": CONNECT_SECONDS,
        }
        options = {
            "node": node.name,
            "session": session.pk,
            "method": TerminalSession.Method.CAPTURE,
            "interface": interface,
        }
        operation = queue_terminal(lab, user, payload, options)
        shown = f"filter {text_filter}" if text_filter else "no filter"
        operation.append_log(
            [f"Capture started by {user.get_username()} on {session.capture_label} ({shown})."]
        )
        session.operation = operation
        session.save(update_fields=["operation", "updated_at"])
        events.record("capture.started", f"{session.capture_label}, lab {lab.name}", user=user)
    logger.info("Capture %s started by user %s on node %s", session.pk, user.pk, node.pk)
    return session


def pcap_filename(session: TerminalSession) -> str:
    """Return the name a pcap is downloaded as: ``<lab>-<node>-<interface>-<start>.pcap``."""
    stamp = timezone.localtime(session.created_at).strftime("%Y%m%d-%H%M%S")
    parts = (session.lab.name, session.node.name, session.capture_interface)
    return "-".join(slugify(part) or "x" for part in parts) + f"-{stamp}.pcap"


def _check_pcap(session: TerminalSession, length: int) -> bool:
    """Check the pcap of ``length`` bytes can be kept for ``session``; True when that pcap is
    already stored (an upload sent again after a lost answer). ``PcapRefused`` otherwise."""
    if session.pcap:
        if session.pcap_size == length:
            return True
        raise PcapRefused(409, "The pcap of this capture was already sent.")
    late = (
        session.status == TerminalSession.Status.ENDED
        and session.ended_at is not None
        and timezone.now() - session.ended_at > LATE_PCAP
    )
    if late:
        raise PcapRefused(409, "The pcap of this capture comes too late.")
    largest = (settings.CAPTURE_MAX_MB << 20) + _UPLOAD_MARGIN
    if length <= 0 or length > largest:
        raise PcapRefused(413, f"The pcap must hold 1 to {largest} bytes.")
    return False


def store_pcap(host: Host, session_id: int, stream, length: int) -> tuple[TerminalSession, bool]:
    """Keep the pcap the daemon of ``host`` uploads for capture ``session_id``: ``length``
    bytes read from ``stream``, while the capture runs or in the ``LATE_PCAP`` after its end,
    within ``CAPTURE_MAX_MB``, stored under ``CAPTURE_ROOT`` with an unguessable name.

    Returns the session and whether that pcap was already kept (the same upload sent again:
    the daemon then takes it as done). The body is read and stored before the row is locked,
    which is held only to check and save: an upload at the speed of a lab host link never
    holds a lock that terminals or lab operations wait for.
    """
    sessions = TerminalSession.objects.filter(
        pk=session_id, host=host, method=TerminalSession.Method.CAPTURE
    )
    session = sessions.select_related("lab", "node").first()
    if session is None:
        raise PcapRefused(404, "No capture of this host has this id.")
    if _check_pcap(session, length):
        return session, True
    with SpooledTemporaryFile(max_size=8 << 20) as spool:
        left = length
        while left > 0:
            chunk = stream.read(min(_UPLOAD_CHUNK, left))
            if not chunk:
                raise PcapRefused(400, "The pcap was cut: send it again.")
            spool.write(chunk)
            left -= len(chunk)
        spool.seek(0)
        name = pcap_filename(session).removesuffix(".pcap")
        stored = capture_storage().save(f"{name}-{secrets.token_urlsafe(16)}.pcap", File(spool))
    try:
        with transaction.atomic():
            locked = sessions.select_for_update(of=("self",)).get()
            if _check_pcap(locked, length):
                # Another upload of the same pcap won the race: keep its file.
                capture_storage().delete(stored)
                return locked, True
            locked.pcap.name = stored
            locked.pcap_size = length
            locked.save(update_fields=["pcap", "pcap_size", "updated_at"])
            if locked.status == TerminalSession.Status.ENDED and locked.operation_id:
                locked.operation.append_log([f"Pcap of {length} B received after the end."])
    except Exception:
        # Refused or not saved: do not leave the file behind.
        capture_storage().delete(stored)
        raise
    logger.info("Capture %s: pcap of %s bytes kept as %s", locked.pk, length, stored)
    return locked, False


def delete_pcap_file(name: str) -> None:
    """Delete the stored pcap ``name`` once the transaction commits (the row may roll back)."""
    if name:
        transaction.on_commit(lambda: capture_storage().delete(name))


def prune_pcaps(now=None) -> int:
    """Delete the pcaps of the captures that ended ``CAPTURE_KEEP_DAYS`` ago; their session and
    operation stay (the audit). Returns the number deleted."""
    now = now or timezone.now()
    old = TerminalSession.objects.filter(
        method=TerminalSession.Method.CAPTURE,
        status=TerminalSession.Status.ENDED,
        ended_at__lt=now - timedelta(days=settings.CAPTURE_KEEP_DAYS),
    ).exclude(pcap="")
    count = 0
    for session in old:
        with transaction.atomic():
            if TerminalSession.objects.filter(pk=session.pk, pcap=session.pcap.name).update(
                pcap=""
            ):
                delete_pcap_file(session.pcap.name)
                count += 1
    return count
