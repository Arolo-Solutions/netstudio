"""Images tab actions of the host page: push an image to the host, remove it.

Both are confirmed in a modal and queue an operation with one job for
the daemon; the tab shows the transfer until its result comes back.
"""

from collections.abc import Callable

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.models import Image
from apps.core.errors import Conflict
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.models import Host
from apps.hosts.services import host_image_counts
from apps.hosts.services.crud import HostCrud
from apps.hosts.views.common import get_host, image_tab_context
from apps.operations.services import ImageTransferRefused, check_remove, check_send


def _images_url(host: Host) -> str:
    """Return the Images tab of the page of ``host``."""
    return reverse("hosts:detail", args=[host.pk]) + "?tab=images"


def _image_list(request: HttpRequest, host: Host) -> HttpResponse:
    """Render the images of the Images tab out of band, filtered as the page the user sees."""
    context = {
        "host": host,
        **image_tab_context(request, host),
        "image_counts": host_image_counts(host),
        "oob": True,
    }
    return render(request, "host/partials/image_list.html", context)


class _ImageActionView(RoleRequiredMixin, View):
    """GET shows the confirmation modal; POST queues the operation, or shows why not."""

    template_name = ""
    check: Callable[[Image, Host], None]
    #: The ``HostCrud`` method that queues the operation.
    action = ""
    done_message = ""

    def _objects(self, pk: int, image_pk: int) -> tuple[Host, Image]:
        """Return the host and the ready image, or raise 404."""
        return get_host(pk), get_object_or_404(Image, pk=image_pk, status=Image.Status.READY)

    def _modal(self, request: HttpRequest, host: Host, image: Image, refused: str, status=200):
        """Render the modal, with the reason of a refusal when there is one."""
        context = {"host": host, "image": image, "refused": refused}
        return vary_on_htmx(render(request, self.template_name, context, status=status))

    def get(self, request: HttpRequest, pk: int, image_pk: int) -> HttpResponse:
        """Render the modal for HTMX (checked first), else go back to the Images tab."""
        host, image = self._objects(pk, image_pk)
        if not is_htmx(request):
            return redirect(_images_url(host))
        try:
            type(self).check(image, host)
        except ImageTransferRefused as exc:
            return self._modal(request, host, image, str(exc))
        return self._modal(request, host, image, "")

    def post(self, request: HttpRequest, pk: int, image_pk: int) -> HttpResponse:
        """Queue the operation: through htmx, the images of the tab out of band (with the
        filters of the page and the count of the tab) and a toast; without htmx, a message and
        the Images tab."""
        host, image = self._objects(pk, image_pk)
        url = _images_url(host)
        try:
            getattr(HostCrud(request.user), self.action)(host.pk, image.pk)
        except Conflict as exc:
            if is_htmx(request):
                return self._modal(request, host, image, str(exc), status=422)
            messages.error(request, str(exc))
            return redirect(url)
        message = self.done_message.format(image=image, host=host)
        if not is_htmx(request):
            messages.success(request, message)
            return redirect(url)
        return end_with_swap(_image_list(request, host), message)


class HostImagePushView(_ImageActionView):
    """Send an image of the library to the host ahead of a lab start."""

    template_name = "host/image_push_modal.html"
    check = check_send
    action = "push_image"
    done_message = "Transfer of {image.reference} to {host.name} queued"


class HostImageRemoveView(_ImageActionView):
    """Remove an image from the host; it stays in the library."""

    template_name = "host/image_remove_modal.html"
    check = check_remove
    action = "remove_image"
    done_message = "Removal of {image.reference} from {host.name} queued"
