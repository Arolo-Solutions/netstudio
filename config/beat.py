"""Celery beat scheduler: django-celery-beat's ``DatabaseScheduler``.

``make worker`` runs beat inside the worker (``-B``). On macOS the beat process is spawned,
not forked, and loads the scheduler before Django is set up, so importing the
django-celery-beat models fails. This module sets Django up first.
"""

import django
from django.apps import apps

if not apps.ready:
    django.setup()

from django_celery_beat.schedulers import DatabaseScheduler  # noqa: E402

__all__ = ["DatabaseScheduler"]
