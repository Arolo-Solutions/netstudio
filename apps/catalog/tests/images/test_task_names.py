"""Celery task names kept across the merge of the images and metrics apps (2026-11-12).

The name of a task is stored in the beat schedule and in the messages already queued: a task
queued under its old name during an upgrade must still find its function.
"""

from django.conf import settings
from django.test import SimpleTestCase

from config.celery import app

#: Name of each moved task, as it was before the merge.
KEPT_NAMES = {
    "apps.images.tasks.build.prepare_build",
    "apps.images.tasks.build.finish_build",
    "apps.images.tasks.sweep_builds",
    "apps.images.tasks.pull.pull_image",
    "apps.images.tasks.sweep_pulls_and_uploads",
    "apps.images.tasks.check_image_updates_all",
    "apps.images.tasks.upload.verify_upload",
    "apps.images.tasks.purge_abandoned_uploads",
    "apps.metrics.tasks.compact_samples",
}


class TaskNameTests(SimpleTestCase):
    """The worker registers the moved tasks under their old names."""

    @classmethod
    def setUpClass(cls) -> None:
        """Import the task modules as the worker does (autodiscovery)."""
        super().setUpClass()
        app.loader.import_default_modules()

    def test_moved_tasks_keep_their_names(self) -> None:
        """Every old name is a registered task."""
        self.assertLessEqual(KEPT_NAMES, set(app.tasks))

    def test_beat_schedule_names_registered_tasks(self) -> None:
        """Each beat entry names a registered task."""
        for key, entry in settings.CELERY_BEAT_SCHEDULE.items():
            with self.subTest(key):
                self.assertIn(entry["task"], app.tasks)
