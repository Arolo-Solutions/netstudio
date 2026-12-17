"""Actions of the host page, each confirmed in a modal.

GET returns the modal for HTMX (``#modal-container``); opened directly, it goes back to the
host page, where the action has its button. POST runs the action, then reloads the
host page: ``HX-Redirect`` for HTMX, a redirect otherwise, with a message in both cases.
The page comes back on the tab the action was taken from: the link that opens the modal
passes ``?tab=``, the modal posts it back in a hidden field.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core import events
from apps.core.errors import Conflict
from apps.core.htmx import end_with_reload, hx_go, hx_trigger, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.forms import ConfirmNameForm
from apps.hosts.models import Host
from apps.hosts.services import assigned_lab_names, in_use_message
from apps.hosts.services.crud import HostCrud
from apps.hosts.versions import served_version
from apps.hosts.views.common import TABS, get_host, remember_token
from apps.operations.services.daemon_upgrade import (
    UpgradeRefused,
    can_upgrade,
    drop_automatic_ask,
    host_busy,
    open_sessions,
    request_upgrade,
)

#: Go to ``url`` with a success ``message`` after an action.
_done = end_with_reload


def _detail_url(host: Host, tab: str = "") -> str:
    """Return the URL of the page of ``host``, on ``tab`` when given."""
    url = reverse("hosts:detail", args=[host.pk])
    return f"{url}?tab={tab}" if tab else url


def _return_tab(request: HttpRequest, default: str = "") -> str:
    """Return the tab the action was taken from (``tab`` in the query or the form)."""
    tab = request.POST.get("tab") or request.GET.get("tab") or default
    return tab if tab in dict(TABS) else default


class _ModalActionView(RoleRequiredMixin, View):
    """GET shows the confirmation modal ``template_name``; subclasses implement ``post()``."""

    template_name = ""
    #: Tab to come back to when the opening link names none.
    default_tab = ""

    def context(self, host: Host, **extra) -> dict:
        """Return the context of the modal, with the tab to come back to."""
        return {"host": host, "return_tab": _return_tab(self.request, self.default_tab), **extra}

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the modal for HTMX, else go back to the host page."""
        host = get_host(pk)
        if not is_htmx(request):
            return redirect(_detail_url(host, _return_tab(request)))
        return vary_on_htmx(render(request, self.template_name, self.context(host)))


class HostTokenView(_ModalActionView):
    """Generate a new enrollment token; the previous one stops working.

    On a registered host it is "Reinstall daemon": the token is bound to the host, so the new
    daemon enrolls the same host, which keeps its history; its enrollment revokes the
    credential of the previous daemon (``apps.daemonapi.services.credentials.enroll``).
    """

    template_name = "host/token_modal.html"

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Issue the token and show it once on the host page, on the Daemon tab."""
        host = get_host(pk)
        enrollment = HostCrud(request.user).issue_token(host.pk)
        remember_token(request, host, enrollment.token)
        if host.status == Host.Status.PENDING:
            tab, message = "", "New token generated, the install command is updated"
        else:
            tab, message = "daemon", "Reinstall token generated: run the command on the host"
        return _done(request, _detail_url(host, tab), message)


class HostRevokeView(_ModalActionView):
    """Revoke the daemon: cut off at once, a new installation is needed."""

    template_name = "host/revoke_modal.html"
    default_tab = "daemon"

    def context(self, host: Host, **extra) -> dict:
        """Add the confirmation form."""
        extra.setdefault("form", ConfirmNameForm(host=host))
        return super().context(host, **extra)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Check the typed name, then revoke."""
        host = get_host(pk)
        form = ConfirmNameForm(request.POST, host=host)
        if not form.is_valid():
            if not is_htmx(request):
                messages.error(request, "The daemon was not revoked: type the host name exactly.")
                return redirect(_detail_url(host, _return_tab(request, "daemon")))
            context = self.context(host, form=form)
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        url = _detail_url(host, _return_tab(request, "daemon"))
        try:
            HostCrud(request.user).revoke(host.pk)
        except Conflict as refused:
            return _done(request, url, str(refused), "error")
        return _done(request, url, "Daemon revoked")


class HostRefreshView(RoleRequiredMixin, View):
    """Ask the daemon for a fresh report ("Refresh"): a ``host.facts`` job.

    No confirmation: HTMX gets a toast, a plain POST goes back to the host page. The Checks
    tab shows the new check at its next poll. An offline daemon cannot answer: the job waits
    in the host queue and the toast says so.
    """

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Opened directly: back to the host page, where the button is."""
        return redirect(_detail_url(get_host(pk)))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Queue the job (or reuse the one still waiting)."""
        host = get_host(pk)
        HostCrud(request.user).refresh(host.pk)
        if host.status == Host.Status.OFFLINE:
            status = "warning"
            message = "The daemon is offline: the report is asked for when it reconnects"
        else:
            status, message = "success", "Daemon asked for a fresh report"
        if not is_htmx(request):
            getattr(messages, status)(request, message)
            return redirect(_detail_url(host))
        return hx_trigger(
            HttpResponse(status=204), "notify", {"status": status, "message": message}
        )


class HostMaintenanceView(_ModalActionView):
    """Put the host in maintenance, or end it."""

    template_name = "host/maintenance_modal.html"

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Set the maintenance flag to the state the dialog asked for (``maintenance`` 1 or 0),
        as the REST API and the MCP tool do: a dialog opened twice, or a stale page, cannot
        flip it back."""
        wanted = {"1": True, "0": False}.get(request.POST.get("maintenance", ""))
        if wanted is None:
            return HttpResponseBadRequest("Reload the page: the maintenance state is missing.")
        host = HostCrud(request.user).set_maintenance(pk, wanted)
        message = "Host in maintenance" if host.maintenance else "Maintenance ended"
        return _done(request, _detail_url(host, _return_tab(request)), message)


class HostDeleteView(_ModalActionView):
    """Delete the host, refused while a lab is assigned to it."""

    template_name = "host/delete_modal.html"

    def context(self, host: Host, **extra) -> dict:
        """Add the confirmation form, and why the host cannot be deleted when it has labs."""
        extra.setdefault("form", ConfirmNameForm(host=host))
        if "in_use" not in extra:
            names = assigned_lab_names(host)
            extra["in_use"] = in_use_message(names) if names else ""
        return super().context(host, **extra)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Check the typed name, then delete; a host with labs stays, with the reason."""
        host = get_host(pk)
        form = ConfirmNameForm(request.POST, host=host)
        if not form.is_valid():
            if not is_htmx(request):
                messages.error(request, "The host was not deleted: type the host name exactly.")
                return redirect(_detail_url(host, "settings"))
            context = self.context(host, form=form)
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        name = host.name
        try:
            HostCrud(request.user).delete(host.pk)
        except Conflict as refused:
            if not is_htmx(request):
                messages.error(request, f"The host was not deleted. {refused}")
                return redirect(_detail_url(host, "settings"))
            context = self.context(host, form=form, in_use=str(refused))
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        return _done(request, reverse("hosts:list"), f"Host {name} deleted")


class HostUpgradeView(_ModalActionView):
    """Update now: queue the update of the daemon from NetStudio."""

    template_name = "host/upgrade_modal.html"
    default_tab = "daemon"

    def context(self, host: Host, **extra) -> dict:
        """Add why the update cannot be asked, and the open terminals it would cut."""
        return super().context(
            host,
            refused=can_upgrade(host),
            sessions=open_sessions(host),
            host_busy=host_busy(host),
            served=served_version(),
            **extra,
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for the update; it starts once no operation runs on the host."""
        host = get_host(pk)
        url = _detail_url(host, _return_tab(request, self.default_tab))
        try:
            request_upgrade(host, request.user)
        except UpgradeRefused as refused:
            messages.error(request, f"The daemon was not updated. {refused}")
            return hx_go(request, url)
        return _done(request, url, "Daemon update asked")


class HostAutoUpdateView(RoleRequiredMixin, View):
    """Switch "Update automatically" of the daemon, from the Daemon tab."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Store the switch and come back to the Daemon tab."""
        host = get_host(pk)
        host.daemon_auto_update = request.POST.get("auto") == "on"
        changes = events.saved_changes(host, ["daemon_auto_update"])
        host.save(update_fields=["daemon_auto_update", "updated_at"])
        if changes:
            events.record("host.changed", f"Host {host.name}", changes=changes)
        if not host.daemon_auto_update:
            drop_automatic_ask(host)
        state = "on" if host.daemon_auto_update else "off"
        return _done(request, _detail_url(host, "daemon"), f"Automatic update {state}")
