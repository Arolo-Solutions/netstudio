"""Files of the daemon installation, served under ``/install/``.

The install script and the systemd unit come from ``daemon/install/`` of the source tree; the
script gets the NetStudio address, version and minimum Docker version filled in. The daemon
binaries come from ``DAEMON_DIST_DIR`` (``/srv/daemon/`` in the web image).
"""

import hashlib
import shlex
from functools import cache
from pathlib import Path

from django.conf import settings

from apps.hosts.services.commands import MIN_DOCKER_VERSION

#: Sources of the script and the unit, in the repository.
INSTALL_SOURCES = Path(settings.BASE_DIR) / "daemon" / "install"
SCRIPT_NAME = "daemon.sh"
UNIT_NAME = "netstudio-daemon.service"
#: Platforms the daemon is built for: ``<os>-<arch>`` of the binary name.
PLATFORMS = frozenset({("linux", "amd64"), ("linux", "arm64")})
BINARY_PREFIX = "netstudio-daemon"


def install_script(server_version: str) -> str:
    """Return ``daemon.sh`` with this NetStudio's address and versions filled in."""
    values = {
        "__NETSTUDIO_URL__": settings.NETSTUDIO_PUBLIC_URL.rstrip("/"),
        "__NETSTUDIO_VERSION__": server_version,
        "__MIN_DOCKER_VERSION__": MIN_DOCKER_VERSION,
    }
    script = (INSTALL_SOURCES / SCRIPT_NAME).read_text()
    for placeholder, value in values.items():
        # Assignments of the script: VAR=__PLACEHOLDER__, quoted here as a shell word.
        script = script.replace(f"={placeholder}\n", f"={shlex.quote(value)}\n")
    return script


def systemd_unit() -> str:
    """Return the systemd unit the script installs."""
    return (INSTALL_SOURCES / UNIT_NAME).read_text()


def binary_name(os_name: str, arch: str) -> str | None:
    """Return the binary file name for a platform, or None if the daemon is not built for it."""
    if (os_name, arch) not in PLATFORMS:
        return None
    return f"{BINARY_PREFIX}-{os_name}-{arch}"


def binary_path(os_name: str, arch: str) -> Path | None:
    """Return the daemon binary for a platform in ``DAEMON_DIST_DIR``, or None if missing."""
    name = binary_name(os_name, arch)
    if name is None:
        return None
    path = Path(settings.DAEMON_DIST_DIR) / name
    return path if path.is_file() else None


def binary_checksum(path: Path) -> str:
    """Return the ``sha256sum`` line of a binary (``<hex>  <name>``), cached until it changes."""
    stat = path.stat()
    return f"{_sha256(path, stat.st_size, stat.st_mtime_ns)}  {path.name}\n"


@cache
def _sha256(path: Path, size: int, mtime_ns: int) -> str:
    """Return the SHA-256 of ``path``; ``size`` and ``mtime_ns`` key the cache."""
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
