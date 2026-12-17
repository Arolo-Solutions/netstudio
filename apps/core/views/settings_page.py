"""The Settings page: the server settings, read-only, for administrators."""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views import View

from apps.core.mixins import RoleRequiredMixin
from apps.core.server_settings import server_settings
from apps.gateway.services.display import gateway_error


class SettingsView(RoleRequiredMixin, View):
    """``/settings/``: the settings of this server (``apps.core.server_settings``), and why the
    lab gateway did not load its last routes, the only place that says it."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the groups of settings and the error of the gateway, if any."""
        context = {"groups": server_settings(), "gateway_error": gateway_error()}
        return render(request, "core/settings.html", context)
