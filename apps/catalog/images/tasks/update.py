"""Daily update check of the registry images."""

import logging

from celery import shared_task

from apps.catalog.images.services.update import check_image_updates_all as run_checks

logger = logging.getLogger(__name__)


@shared_task(name="apps.images.tasks.check_image_updates_all")
def check_image_updates_all() -> dict[str, int]:
    """Compare the tag of every live registry image with its registry (Celery beat, daily).

    No retry: an image whose registry does not answer keeps its last known state and is
    checked again the next day, at a lab start or on demand.
    """
    logger.info("check_image_updates_all started")
    counts = run_checks()
    logger.info("check_image_updates_all: %s", counts)
    return counts
