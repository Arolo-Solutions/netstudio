"""Daemon version checks against ``DAEMON_MIN_VERSION`` and ``DAEMON_LATEST_VERSION``.

Versions are dotted numbers (``0.4.2``); anything after the numbers (``0.5.0-dev``, the build
``+3f2a9c1``) is ignored by the comparisons. The build is compared on its own with the build of
the binaries NetStudio serves (``version.txt`` of ``DAEMON_DIST_DIR``, written by
``make daemon-dist`` and the image build).
"""

import functools
import logging
import re
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

#: File next to the daemon binaries that holds their full version (``0.1.0+<git short sha>``).
DIST_VERSION_FILE = "version.txt"

_NUMBERS = re.compile(r"^v?(\d+(?:\.\d+)*)")


def parse_version(version: str) -> tuple[int, ...] | None:
    """Return ``version`` as a tuple of numbers, or None when it does not start with one."""
    match = _NUMBERS.match((version or "").strip())
    if not match:
        return None
    numbers = [int(part) for part in match.group(1).split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def is_older(version: str, reference: str) -> bool:
    """Return True when ``version`` is older than ``reference``.

    An unreadable ``reference`` sets no limit; an unreadable ``version`` counts as older.
    """
    ref = parse_version(reference)
    if ref is None:
        return False
    current = parse_version(version)
    return current is None or current < ref


def below_minimum(version: str) -> bool:
    """Return True when a daemon ``version`` is below ``DAEMON_MIN_VERSION`` (host in error)."""
    return bool(version) and is_older(version, settings.DAEMON_MIN_VERSION)


def update_available(version: str) -> bool:
    """Return True when a newer daemon than ``version`` is available (``DAEMON_LATEST_VERSION``)."""
    return bool(version) and is_older(version, settings.DAEMON_LATEST_VERSION)


def build_of(version: str) -> str:
    """Return the build of a daemon ``version`` (``3f2a9c1`` of ``0.1.0+3f2a9c1``), or ""."""
    _, _, build = (version or "").strip().partition("+")
    return build


@functools.cache
def _read_served_version(dist_dir: str) -> str:
    """Return the content of ``version.txt`` in ``dist_dir``, read once per process, or ""."""
    path = Path(dist_dir) / DIST_VERSION_FILE
    try:
        return path.read_text(encoding="utf-8").strip()[:64]
    except OSError:
        logger.info("No %s: the build of the daemon served is unknown", path)
        return ""


def served_version() -> str:
    """Return the full version of the daemon binaries NetStudio serves, or "" when unknown."""
    return _read_served_version(str(settings.DAEMON_DIST_DIR))


def build_differs(version: str) -> bool:
    """Return True when a daemon ``version`` is not the build NetStudio serves.

    False when either side is unknown (no report, no ``version.txt`` or no build in it). An
    daemon that reports no build (built before builds were added) differs from a served build.
    """
    served = build_of(served_version())
    return bool(version) and bool(served) and build_of(version) != served
