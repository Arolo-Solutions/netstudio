"""Periodic tasks of the hosts app, scheduled by Celery beat (``CELERY_BEAT_SCHEDULE``).

Celery discovers ``apps.hosts.tasks`` only: the task of the resource history
(``apps.hosts.metrics.tasks``) is imported here so that the worker registers it.
"""

import logging

from celery import shared_task

from apps.hosts.metrics.tasks import compact_samples
from apps.hosts.services import purge_host_checks as purge_checks
from apps.hosts.services import refresh_host_statuses
from apps.operations.services import expire_stale_jobs

__all__ = ["check_host_liveness", "compact_samples", "purge_host_checks"]

logger = logging.getLogger(__name__)


@shared_task
def check_host_liveness() -> dict:
    """Every 30 s: mark silent hosts ``offline`` and expire the jobs lost by daemons."""
    logger.info("Host liveness check started")
    changed = refresh_host_statuses()
    expired = expire_stale_jobs()
    logger.info(
        "Host liveness check done: %d status change(s), %d job(s) expired",
        len(changed),
        len(expired),
    )
    return {"changed": changed, "expired": expired}


@shared_task
def purge_host_checks() -> int:
    """Once a day: delete the host checks older than 30 days."""
    logger.info("Host check purge started")
    deleted = purge_checks()
    logger.info("Host check purge done: %d check(s) deleted", deleted)
    return deleted
