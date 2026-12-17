"""Image builds: the NetStudio side before and after the job of the build host."""

import logging

from celery import shared_task

from apps.catalog.images.services.build import run_finish, run_prepare
from apps.catalog.images.services.build import sweep_builds as sweep

logger = logging.getLogger(__name__)


@shared_task(name="apps.images.tasks.build.prepare_build")
def prepare_build(build_id: int) -> str:
    """Export the recipe repository of build ``build_id`` and queue its ``image.build`` job."""
    build = run_prepare(build_id)
    status = build.status if build else "skipped"
    logger.info("prepare_build(%s): %s", build_id, status)
    return status


@shared_task(name="apps.images.tasks.build.finish_build")
def finish_build(build_id: int) -> str:
    """Run the registry push and template update of build ``build_id``, then end it.

    Called when the archive is verified and when the job ends: it acts once both are done.
    """
    build = run_finish(build_id)
    status = build.status if build else "waiting"
    logger.info("finish_build(%s): %s", build_id, status)
    return status


@shared_task(name="apps.images.tasks.sweep_builds")
def sweep_builds() -> int:
    """Every 5 minutes: resolve the builds a lost task left preparing or finishing."""
    lines = sweep()
    logger.info("sweep_builds: %d build(s) resolved", len(lines))
    return len(lines)
