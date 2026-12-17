"""External management networks of a host: add, edit, remove (administrators).

Each one is a modal opened from the Settings tab (``#modal-container``); opened directly, the
URL goes back to that tab. A saved change reloads the tab with a message; an invalid
form comes back as the modal with status 422.
"""

import logging

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.forms import HostExternalNetworkForm
from apps.hosts.models import Host, HostExternalNetwork
from apps.hosts.services.crud import HostCrud
from apps.hosts.views.common import external_network_rows, get_host, undeclared_networks

logger = logging.getLogger(__name__)


def _settings_url(host: Host) -> str:
    """Return the Settings tab of the page of ``host``."""
    return reverse("hosts:detail", args=[host.pk]) + "?tab=settings"


def _done(request: HttpRequest, host: Host, message: str) -> HttpResponse:
    """Answer a saved or removed network: through htmx, the networks panel of the Settings tab
    out of band, a toast and the dialog closed (the host form above it keeps what is typed in
    it); without htmx, a message and the Settings tab."""
    if not is_htmx(request):
        messages.success(request, message)
        return redirect(_settings_url(host))
    context = {
        "host": host,
        "external_networks": external_network_rows(host),
        "undeclared_networks": undeclared_networks(host),
        "oob": True,
    }
    response = render(request, "host/partials/external_networks.html", context)
    return end_with_swap(response, message)


class _NetworkView(RoleRequiredMixin, View):
    """Shared lookups of the network modals (administrators only)."""

    template_name = "host/network_modal.html"

    def network(self, host: Host, network_pk: int | None) -> HostExternalNetwork | None:
        """Return the external network ``network_pk`` of ``host`` (404), or None."""
        if network_pk is None:
            return None
        return get_object_or_404(HostExternalNetwork, pk=network_pk, host=host)

    def modal(self, request: HttpRequest, host: Host, form, status: int = 200) -> HttpResponse:
        """Render the form modal."""
        context = {"host": host, "form": form, "suggestions": undeclared_networks(host)}
        return vary_on_htmx(render(request, self.template_name, context, status=status))

    def get(self, request: HttpRequest, pk: int, network_pk: int | None = None) -> HttpResponse:
        """Render the modal for HTMX, else go back to the Settings tab.

        A new network takes ``?name=`` and the subnet and gateway the inventory reported for
        that Docker network (the "Declare" link of the Settings tab).
        """
        host = get_host(pk)
        if not is_htmx(request):
            return redirect(_settings_url(host))
        network = self.network(host, network_pk)
        initial = {}
        if network is None and (name := request.GET.get("name", "")):
            item = host.docker_network(name) or {}
            initial = {"docker_network": name, "subnet": item.get("subnet", "")}
        form = HostExternalNetworkForm(instance=network, host=host, initial=initial)
        return self.modal(request, host, form)

    def post(self, request: HttpRequest, pk: int, network_pk: int | None = None) -> HttpResponse:
        """Validate and save the network."""
        host = get_host(pk)
        network = self.network(host, network_pk)
        try:
            saved = HostCrud(request.user).save_network(host.pk, request.POST, network_pk)
        except Invalid as error:
            if not is_htmx(request):
                messages.error(request, "The external network was not saved: check the fields.")
                return redirect(_settings_url(host))
            return self.modal(request, host, error.form, status=422)
        verb = "saved" if network is not None else "added"
        logger.info("Host %s: external network %s %s", host.pk, saved.docker_network, verb)
        return _done(request, host, f"External network {saved.docker_network} {verb}")


class HostNetworkNewView(_NetworkView):
    """Declare an external management network of the host."""


class HostNetworkEditView(_NetworkView):
    """Edit an external management network of the host."""


class HostNetworkDeleteView(_NetworkView):
    """Remove an external management network, refused while a lab uses it."""

    template_name = "host/network_delete_modal.html"

    def context(self, host: Host, network: HostExternalNetwork) -> dict:
        """Return the modal context: the labs that use the network."""
        labs = list(network.labs.order_by("name").values_list("name", flat=True))
        return {"host": host, "network": network, "labs": labs}

    def get(self, request: HttpRequest, pk: int, network_pk: int | None = None) -> HttpResponse:
        """Render the confirmation, or why the network cannot be removed."""
        host = get_host(pk)
        if not is_htmx(request):
            return redirect(_settings_url(host))
        network = self.network(host, network_pk)
        return vary_on_htmx(render(request, self.template_name, self.context(host, network)))

    def post(self, request: HttpRequest, pk: int, network_pk: int | None = None) -> HttpResponse:
        """Remove the declaration; the Docker network on the host is not touched."""
        host = get_host(pk)
        network = self.network(host, network_pk)
        try:
            name = HostCrud(request.user).remove_network(host.pk, network.pk)
        except Conflict:
            name = network.docker_network
            if not is_htmx(request):
                messages.error(request, f"{name} is used by labs: it was not removed.")
                return redirect(_settings_url(host))
            context = self.context(host, network)
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        logger.info("Host %s: external network %s removed", host.pk, name)
        return _done(request, host, f"External network {name} removed")
