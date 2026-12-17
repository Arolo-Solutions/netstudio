"""Registry pull task."""

import logging

from celery import shared_task

from apps.catalog.images.services.pull import run_pull, sweep_lost_pulls
from apps.catalog.images.services.upload import requeue_lost_verifications

logger = logging.getLogger(__name__)


@shared_task(name="apps.images.tasks.pull.pull_image")
def pull_image(image_pk: int) -> str:
    """Pull the archive of the ``pulling`` image ``image_pk`` with skopeo.

    No retry: a failed pull is recorded on the image with its reason, and the administrator
    pulls again once the cause (credentials, tag, rate limit) is fixed.
    """
    image = run_pull(image_pk)
    status = image.status if image else "skipped"
    logger.info("pull_image(%s): %s", image_pk, status)
    return status


@shared_task(name="apps.images.tasks.sweep_pulls_and_uploads")
def sweep_pulls_and_uploads() -> int:
    """Every 5 minutes: fail the pulls and verify again the uploads a lost task left behind."""
    failed = sweep_lost_pulls()
    queued = requeue_lost_verifications()
    logger.info(
        "sweep_pulls_and_uploads: %d pull(s) failed, %d upload(s) queued again",
        len(failed),
        len(queued),
    )
    return len(failed) + len(queued)
