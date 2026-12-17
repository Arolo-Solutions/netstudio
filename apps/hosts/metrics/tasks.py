"""Periodic task of the resource history, scheduled by Celery beat (``CELERY_BEAT_SCHEDULE``).

Registered through ``apps.hosts.tasks``. The task keeps the name it had in the former metrics
app (``apps.metrics.tasks.compact_samples``): the name is stored in the beat schedule and in
the messages already queued, which must still find it after an upgrade.
"""

import logging

from celery import shared_task

from apps.hosts.metrics.services import compact_samples as compact

logger = logging.getLogger(__name__)


@shared_task(name="apps.metrics.tasks.compact_samples")
def compact_samples() -> dict:
    """Every hour: 5-minute averages after 24 h, samples older than 7 days deleted."""
    logger.info("Sample compaction started")
    result = compact()
    logger.info(
        "Sample compaction done: %d host and %d node minute row(s) averaged, %d row(s) deleted",
        result.host_rows,
        result.node_rows,
        result.deleted,
    )
    return {"host_rows": result.host_rows, "node_rows": result.node_rows, "deleted": result.deleted}
