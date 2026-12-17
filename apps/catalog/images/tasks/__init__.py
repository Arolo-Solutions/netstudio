"""Celery tasks of the image library, one file per topic.

Registered through ``apps.catalog.tasks``. Every task keeps the name it had in the former
images app (``apps.images.tasks...``, explicit ``name=``): the names are stored in the beat
schedule and in the messages already queued, which must still find them after an upgrade.
"""

from apps.catalog.images.tasks.build import finish_build, prepare_build, sweep_builds
from apps.catalog.images.tasks.pull import pull_image, sweep_pulls_and_uploads
from apps.catalog.images.tasks.update import check_image_updates_all
from apps.catalog.images.tasks.upload import purge_abandoned_uploads, verify_upload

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
