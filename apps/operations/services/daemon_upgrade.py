"""Update of the daemon from NetStudio (the "Update from NetStudio" button).

An administrator asks for it (``request_upgrade``, Update now), or NetStudio does when the host
updates automatically (``sweep``). The ask waits on the host (``daemon_upgrade_requested_at``)
until no operation runs on the host (``host_busy``: labs, builds, pushes, prunes...), and for the
automatic one until no web terminal or capture is open; then ``dispatch`` queues the
``daemon.upgrade`` job (operation ``daemon_upgrade``). From then until the new daemon reports,
the host is handed no other job (``apps.operations.services.jobs``).
 The daemon swaps its binary and starts it; its result marks the host
updating (``apply_upgrade_result``), the next report of the served version ends it
(``note_report``), none within ``DAEMON_UPGRADE_TIMEOUT`` fails it (``sweep``).
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core import events
from apps.daemonapi.services import install
from apps.hosts.models import Host
from apps.hosts.models.host import OFFLINE_AFTER
from apps.hosts.versions import build_differs, is_older, served_version
from apps.operations.handlers import result_handler
from apps.operations.models import Job, Operation
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)

#: The job type a daemon lists when it updates itself.
JOB_TYPE = Job.Type.DAEMON_UPGRADE.value


class UpgradeRefused(Exception):
    """The update cannot be asked; the message says why."""


def upgrade_timeout() -> timedelta:
    """Return how long NetStudio waits for the report of the new daemon (default 2 min)."""
    return timedelta(seconds=getattr(settings, "DAEMON_UPGRADE_TIMEOUT", 120))


def self_update_enabled() -> bool:
    """Return False when the served release needs ``daemon.sh --upgrade``."""
    return bool(getattr(settings, "DAEMON_SELF_UPDATE", True))


def upgrade_payload() -> dict | None:
    """Return the ``daemon.upgrade`` payload: the served version and the SHA-256 of each binary.

    None when NetStudio serves no version or no binary.
    """
    version = served_version()
    files: dict[str, str] = {}
    for os_name, arch in sorted(install.PLATFORMS):
        if os_name != "linux":
            continue
        path = install.binary_path(os_name, arch)
        if path is not None:
            files[path.name] = install.binary_checksum(path).split()[0]
    if not version or not files:
        return None
    return {"version": version, "files": files}


def wants_upgrade(host: Host) -> bool:
    """Return True when the host does not run the daemon NetStudio serves."""
    served = served_version()
    if not served or not host.daemon_version:
        return False
    return build_differs(host.daemon_version) or is_older(host.daemon_version, served)


def daemon_connected(host: Host) -> bool:
    """Return True when the daemon of ``host`` reports. Maintenance hides it in the status (FS
    4.3), so the last report is read for a host in maintenance."""
    if host.active_credential is None:
        return False
    if host.status in (Host.Status.ONLINE, Host.Status.ERROR):
        return True
    return (
        host.status == Host.Status.MAINTENANCE
        and host.last_seen_at is not None
        and timezone.now() - host.last_seen_at <= OFFLINE_AFTER
    )


def can_upgrade(host: Host) -> str:
    """Return why Update now cannot be asked for ``host``, or "" when it can."""
    if not self_update_enabled():
        return "This release of the daemon is updated by hand: run the command below."
    if not host.daemon_self_updates:
        return "This daemon cannot update itself: update it by hand once, with the command below."
    if not daemon_connected(host):
        return "The daemon is not connected."
    if not wants_upgrade(host):
        return "The daemon is up to date."
    if host.daemon_upgrade_state in ("queued", "updating") or upgrade_running(host):
        return "An update is already asked."
    if upgrade_payload() is None:
        return "NetStudio serves no daemon binary."
    return ""


def upgrade_running(host: Host) -> bool:
    """Return True while a ``daemon_upgrade`` operation of ``host`` is queued or running."""
    return Operation.objects.filter(
        host=host, kind=Operation.Kind.DAEMON_UPGRADE, status__in=Operation.ACTIVE_STATUSES
    ).exists()


def host_busy(host: Host) -> bool:
    """Return True while an operation of ``host`` is queued or running: of a lab, or of the host
    itself (build, push, prune...). Web terminals and captures are not counted (``open_sessions``:
    Update now cuts them, the automatic update waits for them), nor the update itself."""
    return (
        Operation.objects.filter(host=host, status__in=Operation.ACTIVE_STATUSES)
        .exclude(kind__in=(Operation.Kind.TERMINAL, Operation.Kind.DAEMON_UPGRADE))
        .exists()
    )


def open_sessions(host: Host) -> int:
    """Return the web terminals and captures open on ``host`` (their jobs not ended)."""
    return Job.objects.filter(
        host=host,
        type=Job.Type.TERMINAL_SESSION,
        status__in=(Job.Status.QUEUED, *Job.HELD_STATUSES),
    ).count()


def request_upgrade(host: Host, user=None, *, auto: bool = False) -> None:
    """Ask for the update of the daemon of ``host``; it starts when the host is idle.

    Raises ``UpgradeRefused`` with the reason of ``can_upgrade``.
    """
    with transaction.atomic():
        host = Host.objects.select_for_update().get(pk=host.pk)
        if reason := can_upgrade(host):
            raise UpgradeRefused(reason)
        host.daemon_upgrade_requested_at = timezone.now()
        host.daemon_upgrade_auto = auto
        host.daemon_upgrade_target = served_version()
        host.daemon_upgrade_error = ""
        host.save(
            update_fields=[
                "daemon_upgrade_requested_at",
                "daemon_upgrade_auto",
                "daemon_upgrade_target",
                "daemon_upgrade_error",
                "updated_at",
            ]
        )
        if not auto:
            change = ("Version", host.daemon_version, host.daemon_upgrade_target)
            events.record("host.update_asked", f"Host {host.name}", user=user, changes=[change])
    who = "automatic" if auto else (user.get_username() if user is not None else "NetStudio")
    logger.info("Host %s: daemon update to %s asked (%s)", host.pk, host.daemon_upgrade_target, who)
    dispatch(host, user)


def drop_automatic_ask(host: Host) -> bool:
    """Drop the automatic update of ``host`` still waiting for the host to be idle (its switch
    was turned off). An Update now, or a job already queued, is kept. Return True when dropped."""
    with transaction.atomic():
        locked = Host.objects.select_for_update().get(pk=host.pk)
        if (
            locked.daemon_upgrade_requested_at is None
            or not locked.daemon_upgrade_auto
            or upgrade_running(locked)
        ):
            return False
        locked.daemon_upgrade_requested_at = None
        locked.save(update_fields=["daemon_upgrade_requested_at", "updated_at"])
    logger.info("Host %s: automatic daemon update dropped (switched off)", host.pk)
    return True


def dispatch(host: Host, user=None) -> Operation | None:
    """Queue the ``daemon.upgrade`` job of an asked update once the host is idle, else None."""
    with transaction.atomic():
        host = Host.objects.select_for_update().get(pk=host.pk)
        # The ask stays until the result: the host shows "Update queued" while the job waits for
        # the daemon too (lab check 2026-11-10: the state was empty between the two).
        if host.daemon_upgrade_requested_at is None or upgrade_running(host):
            return None
        if host_busy(host) or (host.daemon_upgrade_auto and open_sessions(host)):
            return None
        payload = upgrade_payload()
        if payload is None:
            return _fail(host, "NetStudio serves no daemon binary.")
        operation = create_operation(
            Operation.Kind.DAEMON_UPGRADE,
            host=host,
            user=user,
            jobs=[(Job.Type.DAEMON_UPGRADE, payload)],
        )
        how = "automatic update" if host.daemon_upgrade_auto else "Update now"
        operation.append_log([f"Daemon {host.daemon_version} to {payload['version']} ({how})."])
        host.daemon_upgrade_target = payload["version"]
        host.save(update_fields=["daemon_upgrade_target", "updated_at"])
    logger.info("Host %s: daemon.upgrade queued (operation %s)", host.pk, operation.pk)
    return operation


def _fail(host: Host, reason: str) -> None:
    """Mark the update of ``host`` failed with ``reason`` (the caller holds the row)."""
    host.daemon_upgrade_requested_at = None
    host.daemon_upgrade_started_at = None
    host.daemon_upgrade_error = reason[:500]
    host.save(
        update_fields=[
            "daemon_upgrade_requested_at",
            "daemon_upgrade_started_at",
            "daemon_upgrade_error",
            "updated_at",
        ]
    )
    logger.warning("Host %s: daemon update failed: %s", host.pk, reason)


@result_handler(Job.Type.DAEMON_UPGRADE)
def apply_upgrade_result(job: Job) -> None:
    """Swapped: the host is updating until the new daemon reports. Failed: say why."""
    with transaction.atomic():
        host = Host.objects.select_for_update().get(pk=job.host_id)
        if job.status != Job.Status.SUCCEEDED:
            _fail(host, job.error or "The daemon gave no reason.")
            return
        result = job.result if isinstance(job.result, dict) else {}
        host.daemon_upgrade_requested_at = None
        host.daemon_upgrade_started_at = timezone.now()
        host.daemon_upgrade_target = str(result.get("version") or host.daemon_upgrade_target)[:64]
        host.save(
            update_fields=[
                "daemon_upgrade_requested_at",
                "daemon_upgrade_started_at",
                "daemon_upgrade_target",
                "updated_at",
            ]
        )
    job.operation.append_log(
        [f"Binary replaced by {host.daemon_upgrade_target}: the daemon restarts."]
    )


def _reports_target(version: str, target: str) -> bool:
    """Return True when the reported ``version`` is the ``target`` of the update."""
    if not version or not target:
        return False
    return version == target or ("+" not in target and version.startswith(target + "+"))


def _awaits_report(host: Host) -> bool:
    """Return True while the update of ``host`` is updating, or failed: a report of its target
    after the timeout, or after a lost result, still ends it."""
    return host.daemon_upgrade_started_at is not None or bool(host.daemon_upgrade_error)


def note_report(host: Host) -> None:
    """End an update when the daemon of ``host`` reports its target (heartbeat)."""
    if not _awaits_report(host):
        return
    if not _reports_target(host.daemon_version, host.daemon_upgrade_target):
        return
    with transaction.atomic():
        locked = Host.objects.select_for_update().get(pk=host.pk)
        if not _awaits_report(locked):
            return
        late = locked.daemon_upgrade_started_at is None
        locked.daemon_upgrade_started_at = None
        locked.daemon_upgrade_error = ""
        locked.save(
            update_fields=["daemon_upgrade_started_at", "daemon_upgrade_error", "updated_at"]
        )
    host.daemon_upgrade_started_at = None
    host.daemon_upgrade_error = ""
    operation = (
        Operation.objects.filter(host=host, kind=Operation.Kind.DAEMON_UPGRADE)
        .order_by("-id")
        .first()
    )
    if operation is not None:
        after = " (late: the failure recorded before is cleared)" if late else ""
        operation.append_log([f"Daemon {host.daemon_version} reports: update done{after}."])
    logger.info("Host %s: daemon updated to %s", host.pk, host.daemon_version)


def sweep(now=None) -> dict[str, int]:
    """Minute pass: fail the updates with no report in time, queue the asked ones once the host
    is idle, ask the automatic ones."""
    now = now or timezone.now()
    counts = {"timed_out": 0, "queued": 0, "asked": 0}
    late = Host.objects.filter(daemon_upgrade_started_at__lt=now - upgrade_timeout())
    for host in late:
        with transaction.atomic():
            locked = Host.objects.select_for_update().get(pk=host.pk)
            started = locked.daemon_upgrade_started_at
            if started and started < now - upgrade_timeout():
                minutes = int(upgrade_timeout().total_seconds() // 60) or 1
                _fail(
                    locked,
                    f"No report of {locked.daemon_upgrade_target} within "
                    f"{minutes} minute{'s' if minutes > 1 else ''}.",
                )
                counts["timed_out"] += 1
    for host in Host.objects.filter(daemon_upgrade_requested_at__isnull=False):
        if dispatch(host) is not None:
            counts["queued"] += 1
    if self_update_enabled() and served_version():
        candidates = Host.objects.filter(
            daemon_auto_update=True,
            daemon_upgrade_requested_at__isnull=True,
            daemon_upgrade_started_at__isnull=True,
            # Error included: a daemon below the minimum version is one and needs the
            # update most. Maintenance is left to Update now.
            status__in=(Host.Status.ONLINE, Host.Status.ERROR),
        )
        for host in candidates:
            # A failed automatic update is not tried again for the same version: Update now is.
            if host.daemon_upgrade_error and host.daemon_upgrade_target == served_version():
                continue
            if can_upgrade(host):
                continue
            try:
                request_upgrade(host, auto=True)
            except UpgradeRefused:
                continue
            counts["asked"] += 1
    return counts
