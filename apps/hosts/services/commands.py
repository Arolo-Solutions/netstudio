"""Commands shown on the host page: install, update and uninstall the daemon."""

import ipaddress
import shlex
from urllib.parse import urlsplit

from django.conf import settings

#: Docker version required on a host (lab isolation needs Docker 28 or newer).
MIN_DOCKER_VERSION = "28"


def _server_url() -> str:
    """Return ``NETSTUDIO_PUBLIC_URL`` without a trailing slash."""
    return settings.NETSTUDIO_PUBLIC_URL.rstrip("/")


def _script_url() -> str:
    """Return the URL of the install script."""
    return f"{_server_url()}/install/daemon.sh"


def ca_cert_path() -> str:
    """Return ``DAEMON_CA_CERT`` when the server is in ``https://``, else ``""``.

    It is the path, on the lab host, of the root certificate of a private authority that signed
    the server certificate (Caddy's internal one when NetStudio has no public DNS name).
    """
    if urlsplit(_server_url()).scheme != "https":
        return ""
    return settings.DAEMON_CA_CERT


def _script_flags() -> list[str]:
    """Return the flags the install script needs to reach this server.

    ``--insecure-http`` for a plain HTTP server, ``--ca-cert <path>`` for a private authority.
    """
    if urlsplit(_server_url()).scheme == "http":
        return ["--insecure-http"]
    ca_cert = ca_cert_path()
    return ["--ca-cert", ca_cert] if ca_cert else []


def _script_command(args: list[str]) -> str:
    """Return ``curl ... | sudo sh -s -- <args>``, curl trusting the private authority if any."""
    curl = ["curl", "-fsSL"]
    if ca_cert := ca_cert_path():
        curl += ["--cacert", ca_cert]
    curl.append(_script_url())
    return f"{shlex.join(curl)} | sudo sh -s -- {shlex.join([*args, *_script_flags()])}"


def install_command(token: str) -> str:
    """Return the one-line install command with the enrollment ``token``."""
    return _script_command(["--token", token])


def update_command() -> str:
    """Return the command that updates the daemon in place."""
    return _script_command(["--upgrade"])


def uninstall_command() -> str:
    """Return the command that stops and removes the daemon (``netstudio-daemon uninstall``)."""
    return "sudo netstudio-daemon uninstall"


def server_endpoint() -> str:
    """Return ``host:port`` of NetStudio, which the host must reach (an install prerequisite)."""
    parts = urlsplit(_server_url())
    port = parts.port or (80 if parts.scheme == "http" else 443)
    return f"{parts.hostname}:{port}"


def server_scheme() -> str:
    """Return the scheme of ``NETSTUDIO_PUBLIC_URL`` (``https``, ``http`` in development)."""
    return urlsplit(_server_url()).scheme or "https"


def loopback_server_host() -> str:
    """Return the host of ``NETSTUDIO_PUBLIC_URL`` when it is a loopback address, else ``""``.

    A lab host can never reach NetStudio there: the host page warns above the commands.
    """
    hostname = urlsplit(_server_url()).hostname or ""
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return hostname
    try:
        return hostname if ipaddress.ip_address(hostname).is_loopback else ""
    except ValueError:
        return ""
