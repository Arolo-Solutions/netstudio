"""Verification of uploaded archives and cleanup of abandoned uploads."""

import logging

from celery import shared_task

from apps.catalog.images.services.upload import purge_abandoned_uploads as purge_uploads
from apps.catalog.images.services.upload import run_verify

logger = logging.getLogger(__name__)


@shared_task(name="apps.images.tasks.upload.verify_upload")
def verify_upload(upload_id: int) -> str:
    """Read the complete archive of upload ``upload_id`` and add its image to the library.

    No retry: a refused archive is recorded on the upload with its reason, and the
    administrator uploads a fixed archive.
    """
    upload = run_verify(upload_id)
    status = upload.status if upload else "skipped"
    logger.info("verify_upload(%s): %s", upload_id, status)
    return status


@shared_task(name="apps.images.tasks.purge_abandoned_uploads")
def purge_abandoned_uploads() -> int:
    """Every hour: delete the uploads receiving with no chunk for 24 h."""
    deleted = purge_uploads()
    logger.info("purge_abandoned_uploads: %d upload(s) deleted", deleted)
    return deleted
