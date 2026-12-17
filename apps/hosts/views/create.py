"""Add host: a dialog on the Hosts page, like a new team or a new registry.

The form is short (the host and its lab resources); what to do next, the install command with
the enrollment token, shows on the host page, where a pending host keeps it. So the dialog posts
through htmx: a form error comes back in the dialog (422), a saved host opens its page with a
message. Opened directly (without htmx) the same URL is the Add host page, which posts and
redirects. When the edition allows no more hosts, both go back to the Hosts page, which says so.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_reload, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.forms import HostForm
from apps.hosts.services.crud import HostCrud
from apps.hosts.views.common import remember_token


def _form_response(request: HttpRequest, form: HostForm, status: int = 200) -> HttpResponse:
    """Render the Add host dialog (htmx) or page."""
    name = "host/form_modal.html" if is_htmx(request) else "host/form.html"
    return vary_on_htmx(render(request, name, {"form": form}, status=status))


def _refused(request: HttpRequest, error: Conflict) -> HttpResponse:
    """Go back to the Hosts page with the reason."""
    return end_with_reload(request, reverse("hosts:list"), str(error), "error")


class HostCreateView(RoleRequiredMixin, View):
    """Register a host, then show its install command (administrators)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show an empty form, with the usual defaults."""
        try:
            form = HostCrud(request.user).new_form()
        except Conflict as error:
            return _refused(request, error)
        return _form_response(request, form)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the host and its first enrollment token, then open its page."""
        try:
            enrollment = HostCrud(request.user).create(request.POST)
        except Invalid as error:
            return _form_response(request, error.form, status=422)
        except Conflict as error:
            return _refused(request, error)
        host = enrollment.host
        remember_token(request, host, enrollment.token)
        return end_with_reload(
            request, reverse("hosts:detail", args=[host.pk]), f"Host {host.name} saved"
        )
