"""Concurrent long waits in requests: a wait holds a gunicorn thread.

Three kinds wait: ``wait_operation`` of the MCP server, the output read of a web terminal and
the terminal poll of a daemon. Each takes a slot of its owner (``API_WAITS_PER_USER`` for MCP,
``TERMINAL_WAITS_PER_USER`` for a browser, one per host for a daemon) and a slot of **one pool
shared by all three** (``API_WAITS_TOTAL``, a quarter of workers x threads by default), counted
in the cache shared by the workers (Redis in production), so that together they never hold more
than that many threads. Without a free slot, or when the cache does not answer, the call does
not wait: it answers at once. A slot left by a killed process expires with its counter
(``SLOT_TTL``).
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

#: Lifetime of a counter after its last change, in seconds (longer than any wait).
SLOT_TTL = 120


def _take(key: str, limit: int) -> bool:
    """Count one wait on ``key``; False (and undone) when that goes over ``limit``."""
    cache.add(key, 0, timeout=SLOT_TTL)
    count = cache.incr(key)
    cache.touch(key, SLOT_TTL)
    if count > limit:
        cache.decr(key)
        return False
    return True


def _give(key: str) -> None:
    """Give one wait back on ``key``."""
    with suppress(ValueError):
        cache.decr(key)


@contextmanager
def wait_slot(
    user_id: int, prefix: str = "api-wait", per_user: int | None = None
) -> Iterator[bool]:
    """Yield True when the owner may wait now (a slot taken for the block), else False.

    ``prefix`` names the kind of wait and ``user_id`` its owner (a user, or a host for the
    daemon terminal poll), capped at ``per_user`` (``API_WAITS_PER_USER`` by default); every
    kind shares the server pool ``API_WAITS_TOTAL``.
    """
    keys = [
        (
            f"{prefix}:user:{user_id}",
            settings.API_WAITS_PER_USER if per_user is None else per_user,
        ),
        ("long-wait:all", settings.API_WAITS_TOTAL),
    ]
    taken: list[str] = []
    try:
        for key, limit in keys:
            if limit <= 0 or not _take(key, limit):
                break
            taken.append(key)
    except Exception:
        logger.warning("%s slots not counted: the cache did not answer", prefix)
    allowed = len(taken) == len(keys)
    try:
        yield allowed
    finally:
        for key in taken:
            try:
                _give(key)
            except Exception:
                logger.warning("%s slot not given back: the cache did not answer", prefix)
