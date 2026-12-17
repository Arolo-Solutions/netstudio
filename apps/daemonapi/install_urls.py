"""URLs of the daemon installation, under ``/install/``."""

from django.urls import path, re_path

from apps.daemonapi.views.install import DaemonBinaryView, InstallScriptView, SystemdUnitView

app_name = "install"

#: ``netstudio-daemon-<os>-<arch>``; the view answers 404 for a platform it is not built for.
BINARY = r"netstudio-daemon-(?P<os_name>[a-z0-9]+)-(?P<arch>[a-z0-9]+)"

urlpatterns = [
    path("daemon.sh", InstallScriptView.as_view(), name="script"),
    # The name before the rename (2026-11-03): an old ``agent.sh --upgrade`` command still
    # works and installs the daemon.
    path("agent.sh", InstallScriptView.as_view(), name="script-old"),
    path("netstudio-daemon.service", SystemdUnitView.as_view(), name="unit"),
    re_path(
        rf"^{BINARY}\.sha256$", DaemonBinaryView.as_view(), {"checksum": True}, name="checksum"
    ),
    re_path(rf"^{BINARY}$", DaemonBinaryView.as_view(), name="binary"),
]
