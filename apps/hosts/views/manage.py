"""Manage of the Unmanaged tab: copy a lab started by hand into a NetStudio lab.

``/hosts/<id>/unmanaged/<name>/manage`` (``hosts:unmanaged_manage``):

- GET without ``operation`` queues ``lab.read_topology`` and answers the modal in its
  "reading" state, which asks again with ``?operation=<id>`` every 2 s (``hx-trigger``)
  until the job ends; then the modal shows what NetStudio found and the form.
- POST creates the ``draft`` lab from the same read (``apps.hosts.services.manage``) and goes
  to its page; an invalid form comes back as the modal with status 422.
- POST with ``action=restart`` ("Manage and restart") needs the posted confirmation
  ``confirm_destroy=yes`` too: it creates the lab the same way, then queues
  ``lab.destroy_unmanaged`` on the host; the new lab starts when that succeeded.

For administrators and lab users (the users who can create labs). Opened directly,
the URL goes back to the Unmanaged tab.
"""

import logging

from django.contrib import messages
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict, NotFound
from apps.core.htmx import hx_redirect, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.models import UnmanagedLab
from apps.hosts.services.manage import (
    build_proposal,
    read_operation,
    read_result,
    request_read,
)
from apps.hosts.services.manage_crud import ManageCrud, ManageInvalid
from apps.labs.services.hand_run import destroy_command
from apps.labs.services.labs import CLOSED_HOST_STATUSES
from apps.labs.views.common import lab_url
from apps.labs.views.list import CREATOR_ROLES
from apps.operations.models import Operation

logger = logging.getLogger(__name__)

#: How often the "reading" modal asks whether the daemon has answered.
POLL_EVERY = "2s"


def unmanaged_url(host_id: int) -> str:
    """Return the Unmanaged tab of the page of host ``host_id``."""
    return reverse("hosts:detail", args=[host_id]) + "?tab=unmanaged"


class HostUnmanagedManageView(RoleRequiredMixin, View):
    """GET reads the lab on the host and shows the proposal; POST creates the lab."""

    roles = CREATOR_ROLES
    template_name = "host/manage_modal.html"

    def _hand_run(self, pk: int, name: str) -> UnmanagedLab:
        """Return the unmanaged lab ``name`` of host ``pk`` that heads its group, or 404."""
        try:
            return ManageCrud(self.request.user).hand_run(pk, name)
        except NotFound:
            raise Http404("No such unmanaged lab") from None

    def _modal(self, request: HttpRequest, hand_run: UnmanagedLab, status: int = 200, **extra):
        """Render the modal in the state given by ``extra``."""
        context = {
            "hand_run": hand_run,
            "host": hand_run.host,
            "group": list(hand_run.grouped.order_by("name")),
            "poll_every": POLL_EVERY,
            **extra,
        }
        return vary_on_htmx(render(request, self.template_name, context, status=status))

    def _blocked(self, request: HttpRequest, hand_run: UnmanagedLab) -> HttpResponse | None:
        """Return the modal that says why Manage cannot run, or None when it can."""
        if hand_run.managed_as_id:
            return self._modal(request, hand_run, managed=hand_run.managed_as)
        host = hand_run.host
        if host.status in CLOSED_HOST_STATUSES:
            state = host.get_status_display().lower()
            return self._modal(
                request, hand_run, failed=f"Host {host.name} is {state}: no lab is created there."
            )
        return None

    def get(self, request: HttpRequest, pk: int, name: str) -> HttpResponse:
        """Queue the read, or show where it is, or show the proposal."""
        hand_run = self._hand_run(pk, name)
        if not is_htmx(request):
            return redirect(unmanaged_url(hand_run.host_id))
        blocked = self._blocked(request, hand_run)
        if blocked is not None:
            return blocked
        operation_id = request.GET.get("operation")
        if operation_id:
            operation = read_operation(hand_run.host, operation_id)
            if operation is None:
                raise Http404("No such read")
        else:
            operation = request_read(hand_run, request.user)
        return self._show(request, hand_run, operation)

    def _show(self, request, hand_run, operation: Operation, status: int = 200, **extra):
        """Render the modal for ``operation``: reading, failed, or the proposal.

        ``?mgmt_network=`` (the choice of the dialog, which asks again when it changes) or
        the posted one picks the management network; by default the external network of
        the host the lab uses today, if any.
        """
        if operation.is_active:
            return self._modal(request, hand_run, reading=operation)
        topology, error = read_result(operation)
        if topology is None:
            return self._modal(request, hand_run, failed=error, operation=operation)
        choice = request.POST.get("mgmt_network") or request.GET.get("mgmt_network") or None
        proposal = build_proposal(hand_run, topology, choice, request.user)
        values = extra.pop("values", None)
        if values is None:
            values = {row.name: row.proposed for row in proposal.nodes}
        errors = extra.get("address_errors") or {}
        for row in proposal.nodes:
            row.value = values.get(row.name, "")
            row.error = errors.get(row.name, "")
        context = {
            "operation": operation,
            "proposal": proposal,
            "destroy_commands": [
                destroy_command(lab) for lab in [hand_run, *hand_run.grouped.order_by("name")]
            ],
            "lab_name": extra.pop("lab_name", hand_run.name),
            **extra,
        }
        return self._modal(request, hand_run, status=status, **context)

    def post(self, request: HttpRequest, pk: int, name: str) -> HttpResponse:
        """Check the form, then create the lab and open its page (``ManageCrud.manage``)."""
        hand_run = self._hand_run(pk, name)
        url = unmanaged_url(hand_run.host_id)
        blocked = self._blocked(request, hand_run)
        if blocked is not None:
            if not is_htmx(request):
                messages.error(request, "The lab was not created.")
                return redirect(url)
            return blocked
        data = {
            "operation": request.POST.get("operation"),
            "name": request.POST.get("name", ""),
            "mgmt_network": request.POST.get("mgmt_network") or None,
            "subnet": request.POST.get("subnet", ""),
            "addresses": {
                key.removeprefix("addr_"): value
                for key, value in request.POST.items()
                if key.startswith("addr_")
            },
            "restart": request.POST.get("action") == "restart",
            # The tick box of "Manage and restart" names the lab started by hand.
            "confirm_destroy": hand_run.name
            if request.POST.get("confirm_destroy") == "yes"
            else "",
        }
        try:
            managed = ManageCrud(request.user).manage(pk, name, data)
        except ManageInvalid as exc:
            context = dict(exc.context)
            refused = exc.message if context.pop("refused", False) else ""
            if not is_htmx(request):
                messages.error(request, refused or "The lab was not created: check the fields.")
                return redirect(url)
            if context.get("values") is None:
                context.pop("values", None)
            return self._show(
                request, hand_run, exc.operation, status=422, refused=refused, **context
            )
        except Conflict as exc:
            if exc.code == "read_failed":
                return self._modal(request, hand_run, status=422, failed=exc.message)
            raise Http404("No such read") from None
        except NotFound:
            raise Http404("No such read") from None
        lab = managed.lab
        if managed.notes:
            messages.warning(request, f"Check the new lab: {'; '.join(managed.notes)}.")
        messages.success(request, f"Lab {lab.name} created from {hand_run.name} as draft")
        if managed.destroy_error:
            messages.error(request, managed.destroy_error)
        elif managed.destroy is not None:
            messages.info(
                request,
                f"The lab {hand_run.name} started by hand is being stopped on"
                f" {hand_run.host.name}"
                f" (volumes kept). {lab.name} starts once it is gone; if this stop fails, it"
                " stays a draft and the Activity log tells why.",
            )
        target = lab_url(lab)
        return hx_redirect(target) if is_htmx(request) else redirect(target)
