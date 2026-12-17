"""Volumes tab action of the host page: remove an orphan volume.

An orphan is a volume labelled by NetStudio that no lab volume owns any more (its lab was
deleted while the volume could not be removed, or the database was restored). The removal is
confirmed in a modal and queues a ``volumes.remove`` job; administrators only (host pages).
"""

from django.contrib import messages
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Conflict
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.models import Host, OrphanVolume
from apps.hosts.services.crud import HostCrud
from apps.hosts.views.common import get_host, volume_tab_context


def _volumes_url(host: Host) -> str:
    """Return the Volumes tab of the page of ``host``."""
    return reverse("hosts:detail", args=[host.pk]) + "?tab=volumes"


class HostVolumeRemoveView(RoleRequiredMixin, View):
    """GET shows the confirmation; POST queues the removal, or shows why not."""

    template_name = "host/volume_remove_modal.html"

    def _objects(self, pk: int, name: str) -> tuple[Host, OrphanVolume]:
        """Return the host and its orphan volume ``name``, or raise 404."""
        host = get_host(pk)
        orphan = OrphanVolume.objects.filter(host=host, name=name).first()
        if orphan is None:
            raise Http404("No such orphan volume")
        return host, orphan

    def _modal(self, request: HttpRequest, host, orphan, refused: str = "", status: int = 200):
        """Render the modal, with the reason of a refusal when there is one."""
        context = {"host": host, "orphan": orphan, "refused": refused}
        return vary_on_htmx(render(request, self.template_name, context, status=status))

    def get(self, request: HttpRequest, pk: int, name: str) -> HttpResponse:
        """Render the modal for HTMX, else go back to the Volumes tab."""
        host, orphan = self._objects(pk, name)
        if not is_htmx(request):
            return redirect(_volumes_url(host))
        return self._modal(request, host, orphan)

    def post(self, request: HttpRequest, pk: int, name: str) -> HttpResponse:
        """Queue the removal: through htmx, the Volumes tab out of band (the volume shows its
        removal queued) and a toast; without htmx, a message and the Volumes tab."""
        host, orphan = self._objects(pk, name)
        url = _volumes_url(host)
        try:
            HostCrud(request.user).remove_volume(host.pk, orphan.name)
        except Conflict as exc:
            if is_htmx(request):
                return self._modal(request, host, orphan, str(exc), status=422)
            messages.error(request, str(exc))
            return redirect(url)
        message = f"Removal queued for {orphan.name}"
        if not is_htmx(request):
            messages.success(request, message)
            return redirect(url)
        context = {"host": host, **volume_tab_context(host), "oob": True}
        response = render(request, "host/partials/tab_volumes.html", context)
        return end_with_swap(response, message)
