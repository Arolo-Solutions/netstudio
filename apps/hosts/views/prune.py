""" "Free disk space" of the host page (Disk panel), administrators only.

GET opens the dialog: it asks the daemon what can be freed (``host.disk_usage``) and polls
until the answer is there (``?operation=<id>`` returns the dialog body), then shows each type
with its size. POST queues the prune of the chosen types and goes back to the Overview tab;
the result is logged in the host activity.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict
from apps.core.htmx import hx_go, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.models import Host
from apps.hosts.services.crud import HostCrud
from apps.hosts.views.common import get_host
from apps.operations.models import Job, Operation
from apps.operations.services.prune import (
    CHOICE_KEYS,
    active_prune,
    disk_report,
    read_disk_usage,
)

#: How often the dialog asks whether the daemon answered.
POLL = "2s"


def _overview_url(host: Host) -> str:
    """Return the Overview tab of the page of ``host``."""
    return reverse("hosts:detail", args=[host.pk]) + "?tab=overview"


class HostPruneView(RoleRequiredMixin, View):
    """The "Free disk space" dialog and its form."""

    template_name = "host/prune_modal.html"
    body_template = "host/partials/prune_body.html"

    def _context(self, host: Host, operation: Operation, **extra) -> dict:
        """Return the dialog context: waiting, failed, or the types with their sizes."""
        job = operation.jobs.order_by("sequence").first()
        context = {
            "host": host,
            "operation": operation,
            "poll": POLL,
            "busy": active_prune(host),
            "chosen": extra.pop("chosen", None),
        }
        if operation.status == Operation.Status.SUCCEEDED and job is not None:
            context["report"] = disk_report(host, job.result or {})
        elif operation.status in (Operation.Status.FAILED, Operation.Status.CANCELLED):
            context["failure"] = (job.error if job else "") or operation.summary or "No answer."
        elif job is not None and job.status == Job.Status.QUEUED:
            context["waiting_daemon"] = host.status != Host.Status.ONLINE
        context.update(extra)
        return context

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the dialog for HTMX (or its body while it polls), else go to the host page."""
        host = get_host(pk)
        if not is_htmx(request):
            return redirect(_overview_url(host))
        operation_id = request.GET.get("operation", "")
        operation = None
        if operation_id.isdigit():
            operation = Operation.objects.filter(
                pk=int(operation_id), host=host, kind=Operation.Kind.HOST_DISK_USAGE
            ).first()
        if operation is not None:
            context = self._context(host, operation)
            return vary_on_htmx(render(request, self.body_template, context))
        operation = read_disk_usage(host, request.user)
        return vary_on_htmx(render(request, self.template_name, self._context(host, operation)))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Queue the prune of the chosen types; the dialog says why when it is refused."""
        host = get_host(pk)
        chosen = {key for key in request.POST.getlist("types") if key in CHOICE_KEYS}
        url = _overview_url(host)
        try:
            HostCrud(request.user).prune(host.pk, chosen)
        except Conflict as refused:
            if not is_htmx(request):
                messages.error(request, str(refused))
                return redirect(url)
            operation = read_disk_usage(host, request.user)
            context = self._context(host, operation, refused=str(refused), chosen=chosen)
            return vary_on_htmx(render(request, self.template_name, context, status=422))
        messages.success(request, "Freeing disk space: the result shows in the host activity")
        return hx_go(request, url)
