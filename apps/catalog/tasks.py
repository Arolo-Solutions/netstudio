"""Celery tasks of the catalog app.

Celery discovers ``apps.catalog.tasks`` only: the tasks of the image library
(``apps.catalog.images.tasks``) are imported here so that the worker registers them.
"""

from apps.catalog.images.tasks import (
    check_image_updates_all,
    finish_build,
    prepare_build,
    pull_image,
    purge_abandoned_uploads,
    sweep_builds,
    sweep_pulls_and_uploads,
    verify_upload,
)

__all__ = [
    "check_image_updates_all",
    "finish_build",
    "prepare_build",
    "pull_image",
    "purge_abandoned_uploads",
    "sweep_builds",
    "sweep_pulls_and_uploads",
    "verify_upload",
]
