"""Wake-ups of the terminal long-polls: PostgreSQL LISTEN / NOTIFY.

A waiting request LISTENs on its channel before it reads the rows, then sleeps until a
notification or ``STEP`` seconds, whichever comes first, and reads again: a missed
notification costs at most a second, never a chunk. A write NOTIFYs the channel in its
transaction; PostgreSQL delivers it at the commit. Channels are built from integer ids only.

Inside a transaction (the tests) LISTEN would only start at the commit: the waiter then just
sleeps ``STEP`` at a time.
"""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connection

logger = logging.getLogger(__name__)

#: Longest sleep between two reads of a waiting request, in seconds.
STEP = 1.0


def host_channel(host_id: int) -> str:
    """Return the channel the daemon poll of host ``host_id`` waits on (input, size, close)."""
    return f"ns_term_host_{int(host_id)}"


def session_channel(session_id: int) -> str:
    """Return the channel the browser of session ``session_id`` waits on (output, state)."""
    return f"ns_term_session_{int(session_id)}"


def notify(*channels: str) -> None:
    """Wake the requests waiting on ``channels`` (at the commit of the current transaction)."""
    try:
        with connection.cursor() as cursor:
            for channel in channels:
                cursor.execute("SELECT pg_notify(%s, '')", [channel])
    except Exception:
        logger.warning("Terminal wake-up not sent: the waiters read again within a second")


class Waiter:
    """Sleeps until a notification on the channels listened to, or a timeout."""

    def __init__(self, listening: bool) -> None:
        """``listening``: LISTEN worked; else ``wait`` only sleeps."""
        self.listening = listening

    def wait(self, timeout: float) -> None:
        """Return after a notification or ``timeout`` seconds (``STEP`` at most)."""
        timeout = max(0.0, min(timeout, STEP))
        if not self.listening:
            time.sleep(timeout)
            return
        try:
            for _ in connection.connection.notifies(timeout=timeout, stop_after=1):
                break
        except Exception:
            logger.warning("Terminal wake-up lost: reading again")
            self.listening = False
            time.sleep(timeout)


@contextmanager
def listening(channel: str) -> Iterator[Waiter]:
    """LISTEN on ``channel`` for the block; yield its ``Waiter``. UNLISTEN at the end."""
    listened = False
    if not connection.in_atomic_block:
        try:
            connection.ensure_connection()
            with connection.cursor() as cursor:
                cursor.execute(f"LISTEN {channel}")
            listened = True
        except Exception:
            logger.warning("Terminal LISTEN failed: polling once a second")
    try:
        yield Waiter(listened)
    finally:
        if listened:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(f"UNLISTEN {channel}")
            except Exception:
                logger.warning("Terminal UNLISTEN failed")
