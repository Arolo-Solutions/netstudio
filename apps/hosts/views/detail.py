"""Host page: install procedure or summary and tabs."""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Invalid
from apps.core.htmx import hx_go, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.forms import HostForm
from apps.hosts.models import Host
from apps.hosts.services.crud import HostCrud
from apps.hosts.views.common import (
    detail_context,
    get_host,
    poll_key,
    selected_tab,
    tab_counts,
)


class HostDetailView(RoleRequiredMixin, View):
    """The page of one host. ``?tab=`` picks the tab; HTMX gets only the tab content."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the page, or the tab fragment for HTMX tab clicks."""
        host = get_host(pk)
        tab = selected_tab(request)
        context = detail_context(request, host, tab)
        if tab == "settings":
            context["form"] = HostForm(instance=host)
        target = request.headers.get("HX-Target") if is_htmx(request) else None
        if target == "tab-content":
            context["tab_fragment"] = True
            return vary_on_htmx(render(request, context["tab_template"], context))
        if target == "host-images" and tab == "images":
            # The tab count follows the rows (push, remove) out of band.
            context["oob"] = True
            return vary_on_htmx(render(request, "host/partials/image_rows.html", context))
        return vary_on_htmx(render(request, "host/detail.html", context))


class HostStatusView(RoleRequiredMixin, View):
    """Polled by the host page: reload it when the host status changes, and keep
    the counters of its tabs up to date between two reloads."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Answer the counters of the tabs while the status is the one the page shows, else ask for
        a reload."""
        host = get_host(pk)
        if not is_htmx(request):
            return redirect("hosts:detail", pk=host.pk)
        if request.GET.get("seen") == poll_key(host):
            counts = tab_counts(host, host.status == Host.Status.PENDING)
            return vary_on_htmx(render(request, "host/partials/tab_counts.html", counts))
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return vary_on_htmx(response)


class HostEditView(RoleRequiredMixin, View):
    """Save the Settings tab (name, addresses, note and lab resources can change)."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """The form lives on the Settings tab."""
        return redirect(reverse("hosts:detail", args=[pk]) + "?tab=settings")

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Validate and save; the tab comes back with errors on 422."""
        host = get_host(pk)
        try:
            HostCrud(request.user).update(host.pk, request.POST)
        except Invalid as error:
            host.refresh_from_db()
            context = detail_context(request, host, "settings", form=error.form)
            template = "host/partials/tab_settings.html" if is_htmx(request) else "host/detail.html"
            return vary_on_htmx(render(request, template, context, status=422))
        messages.success(request, "Host settings saved")
        url = reverse("hosts:detail", args=[host.pk]) + "?tab=settings"
        return hx_go(request, url)
