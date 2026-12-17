"""Daemon installation files under ``/install/``.

Public on purpose: the host runs ``curl ... | sudo sh`` before it has any credential. Nothing
here is secret: the enrollment token is in the command, never in these files.
"""

from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.views import View

from apps.daemonapi.services import install
from apps.daemonapi.views.base import VERSION_HEADER, server_version

SHELL = "text/x-shellscript; charset=utf-8"
TEXT = "text/plain; charset=utf-8"


class InstallScriptView(View):
    """``GET /install/daemon.sh``: the install script for this NetStudio (public)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the script with the server address and version filled in."""
        response = HttpResponse(install.install_script(server_version()), content_type=SHELL)
        response[VERSION_HEADER] = server_version()
        response["Cache-Control"] = "no-store"
        return response


class SystemdUnitView(View):
    """``GET /install/netstudio-daemon.service``: the unit the script installs (public)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the unit file."""
        response = HttpResponse(install.systemd_unit(), content_type=TEXT)
        response["Cache-Control"] = "no-store"
        return response


class DaemonBinaryView(View):
    """``GET /install/netstudio-daemon-<os>-<arch>[.sha256]``: binary or checksum (public)."""

    def get(self, request: HttpRequest, os_name: str, arch: str, checksum: bool = False):
        """Return the binary of this NetStudio version, or its ``sha256sum`` line."""
        path = install.binary_path(os_name, arch)
        if path is None:
            raise Http404("No daemon binary for this platform.")
        if checksum:
            response = HttpResponse(install.binary_checksum(path), content_type=TEXT)
        else:
            response = FileResponse(
                path.open("rb"),
                as_attachment=True,
                filename=path.name,
                content_type="application/octet-stream",
            )
        response[VERSION_HEADER] = server_version()
        response["Cache-Control"] = "no-store"
        return response
