"""Celery application: Redis broker, tasks discovered in each Django app.

The worker and beat keep the ``LOGGING`` of the Django settings instead of Celery's own
handlers, so their lines go through the secrets filter too, with the task id as
the request id (every log line carries a request id).
"""

import os
from contextlib import suppress
from logging.config import dictConfig

from celery import Celery
from celery.signals import celeryd_after_setup, setup_logging, task_postrun, task_prerun

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("netstudio")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@setup_logging.connect
def use_django_logging(**kwargs) -> None:
    """Configure the worker logs from ``settings.LOGGING`` (Celery then adds no handler)."""
    from django.conf import settings

    dictConfig(settings.LOGGING)


@celeryd_after_setup.connect
def no_rudimentary_child_logging(**kwargs) -> None:
    """Keep the embedded beat (``-B``) on ``LOGGING`` from its first line.

    Celery leaves ``_MP_FORK_LOG*`` in the environment for billiard: a spawned child (macOS)
    then adds its own handler, in Celery's format and without the secrets filter, before
    Django's logging is set up in it. Without the level, billiard adds none.
    """
    os.environ.pop("_MP_FORK_LOGLEVEL_", None)


@task_prerun.connect
def set_request_id(task_id: str | None = None, task=None, **kwargs) -> None:
    """Write the task id on the log lines of the task (a request id on every line)."""
    from apps.core.logfilters import request_id

    task.request.netstudio_log_token = request_id.set((task_id or "-")[:12])


@task_postrun.connect
def reset_request_id(task=None, **kwargs) -> None:
    """Back to ``-`` once the task is done."""
    from apps.core.logfilters import request_id

    token = getattr(task.request, "netstudio_log_token", None)
    if token is not None:
        with suppress(ValueError):  # set in another context: nothing to restore here
            request_id.reset(token)
