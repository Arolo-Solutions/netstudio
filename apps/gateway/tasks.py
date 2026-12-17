"""Celery task of the lab gateway.

``request_sync`` is called by the receivers (``signals.py``) after any change that alters the
routes. It queues one ``sync_gateway`` about 2 s after the commit; the changes of those 2 s
share it (a cache key that ends with them). Beat also runs the task every 10 min, which repairs
a change no receiver saw (a ``QuerySet.update``). A sync Caddy did not accept (a restart during
a deploy) is tried again after a minute, five times.
"""

import logging
from dataclasses import asdict

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from apps.gateway.services.sync import sync_gateway as services_sync

logger = logging.getLogger(__name__)

#: Cache key held while a sync is queued.
QUEUED_KEY = "gateway:sync-queued"
#: Seconds between the first change and the sync.
DEBOUNCE = 2
#: Life of the key: the debounce, no longer. The task starts after it, so it reads every change
#: the key held back; and a cache the worker does not share (no ``CACHE_URL``: one per process)
#: or a lost task never blocks the changes that follow.
QUEUED_TIMEOUT = DEBOUNCE


#: Tries again after a failed load, and the wait between them (s).
MAX_RETRIES = 5
RETRY_DELAY = 60


@shared_task(bind=True, max_retries=MAX_RETRIES)
def sync_gateway(self) -> dict:
    """Rewrite the Caddy routes snippet if it changed and have Caddy load it (``services.sync``)."""
    try:
        cache.delete(QUEUED_KEY)
    except Exception:
        logger.exception("Gateway: queue key not freed, the sync runs anyway")
    logger.debug("Gateway sync started")
    result = services_sync()  # a write logs its own line
    logger.debug("Gateway sync: %s", result)
    if result.state == "failed" and self.request.retries < MAX_RETRIES:
        raise self.retry(countdown=RETRY_DELAY)
    return asdict(result)


def _queue() -> None:
    """Queue a sync unless one is already waiting; best effort.

    Runs after the commit of a request or a daemon report: a broker or cache down must not turn
    it into an error. The beat run repairs a sync lost here.
    """
    try:
        if cache.add(QUEUED_KEY, 1, timeout=QUEUED_TIMEOUT):
            try:
                sync_gateway.apply_async(countdown=DEBOUNCE)
            except Exception:
                cache.delete(QUEUED_KEY)
                raise
    except Exception:
        logger.exception("Gateway sync not queued: the beat run will catch up")


def request_sync() -> None:
    """Ask for a sync after the current transaction commits; nothing when the gateway is off."""
    if settings.GATEWAY_DOMAIN:
        transaction.on_commit(_queue)
