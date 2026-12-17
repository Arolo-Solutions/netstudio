"""Host liveness and check retention, run by Celery beat."""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.hosts.models import Host, HostCheck

logger = logging.getLogger(__name__)

#: Host checks older than this are purged.
KEEP_CHECKS = timedelta(days=30)


def refresh_host_statuses(now=None) -> dict[int, str]:
    """Recompute the status of every host; return ``{host id: new status}`` for the changes.

    A host whose daemon was not heard of for a minute turns ``offline``. Only hosts
    whose status changes are locked and saved, so the steady state writes nothing.
    """
    now = now or timezone.now()
    changed: dict[int, str] = {}
    for host in Host.objects.select_related("daemon_credential"):
        if host.compute_status(now) == (host.status, host.error_message):
            continue
        with transaction.atomic():
            locked = (
                Host.objects.select_for_update(of=("self",))
                .select_related("daemon_credential")
                .get(pk=host.pk)
            )
            if locked.refresh_status(now):
                changed[locked.pk] = locked.status
        if locked.pk in changed:
            logger.info("Host %s (%s) is now %s", locked.pk, locked.name, locked.status)
    return changed


def purge_host_checks(now=None) -> int:
    """Delete the host checks older than 30 days; return how many were deleted."""
    now = now or timezone.now()
    deleted, _ = HostCheck.objects.filter(created_at__lt=now - KEEP_CHECKS).delete()
    return deleted
