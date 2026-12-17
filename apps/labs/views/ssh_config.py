"""``/labs/<id>/ssh-config``: the SSH client file of a lab.
Read access: the Access tab already shows the host and its ports."""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.core.htmx import is_htmx
from apps.core.mixins import LabAccessMixin
from apps.gateway.services.ssh import lab_ssh_commands, lab_ssh_config
from apps.gateway.ssh_config import INCLUDE_LINE, SETUP_COMMAND, install_command
from apps.labs.views.common import lab_url


def ssh_file_name(lab_id: int) -> str:
    """Name of the downloaded file."""
    return f"lab-{lab_id}.conf"


class LabSshConfigView(LabAccessMixin, View):
    """The dialog for HTMX, the file with ``?download=1``, else the Access tab."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the dialog or return the file."""
        if request.GET.get("download"):
            response = HttpResponse(
                lab_ssh_config(self.lab), content_type="text/plain; charset=utf-8"
            )
            response["Content-Disposition"] = f'attachment; filename="{ssh_file_name(self.lab.pk)}"'
            return response
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "access"))
        config = lab_ssh_config(self.lab)
        context = {
            "lab": self.lab,
            "config": config,
            "has_hosts": "\nHost " in config,
            "include_line": INCLUDE_LINE,
            "file_name": ssh_file_name(self.lab.pk),
            "setup_command": SETUP_COMMAND,
            "install_command": install_command(config, ssh_file_name(self.lab.pk)),
            "connect_commands": sorted(lab_ssh_commands(self.lab).values()),
        }
        return render(request, "lab/ssh_config_modal.html", context)
