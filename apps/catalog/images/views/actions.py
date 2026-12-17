"""Row actions of the Library: push to hosts, delete, vendor and OS.

- ``/images/<id>/push``: the "Push to hosts" dialog (``#modal-container`` through htmx, a page
  when opened directly) lists every host; its POST (``hosts``) queues one transfer per host.
- ``/images/<id>/delete``: the confirmation, or why the image cannot be deleted; its POST
  deletes the image and its older copies.
- ``/images/<id>/platform``: the vendor and OS / model of the image; empty fields show the derived
  values again.

Both go back to the Library tab with a message once done (``HX-Redirect`` through htmx).
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.images.forms import ImagePlatformForm
from apps.catalog.images.services import delete, push
from apps.catalog.images.services.crud import ImageCrud
from apps.catalog.models import Image
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import hx_redirect, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _library_url() -> str:
    """URL of the Library tab."""
    return reverse("images:list") + "?tab=library"


def _done(request: HttpRequest, message: str, ok: bool = True) -> HttpResponse:
    """Go back to the library with ``message``."""
    (messages.success if ok else messages.error)(request, message)
    return hx_redirect(_library_url()) if is_htmx(request) else redirect(_library_url())


class ImagePushView(RoleRequiredMixin, View):
    """Push a ready image to one or several hosts ahead of a lab start."""

    def _render(self, request, image: Image, error: str = "", selected=(), status: int = 200):
        """The dialog (htmx) or the page."""
        choices = push.host_choices(image)
        context = {
            "image": image,
            "choices": choices,
            "selectable": sum(choice.selectable for choice in choices),
            "selected": {str(pk) for pk in selected},
            "error": error,
        }
        template = "image/push_modal.html" if is_htmx(request) else "image/push.html"
        return vary_on_htmx(render(request, template, context, status=status))

    def _image(self, pk: int) -> Image:
        """The live ready image ``pk``."""
        return get_object_or_404(Image.objects.live(), pk=pk, status=Image.Status.READY)

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the hosts, the ones that can receive the image ticked first."""
        image = self._image(pk)
        return self._render(request, image)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Queue the transfers, or show why none could be queued."""
        image = self._image(pk)
        selected = [int(value) for value in request.POST.getlist("hosts") if value.isdigit()]
        if not selected:
            return self._render(request, image, "Select at least one host.", status=422)
        queued, refused = push.push_image(image, selected, request.user)
        if not queued:
            return self._render(request, image, " ".join(refused), selected, status=422)
        message = f"Transfer of {image.reference} queued to {', '.join(queued)}"
        if refused:
            messages.error(request, " ".join(refused))
        return _done(request, message)


class ImageDeleteView(RoleRequiredMixin, View):
    """Delete an image no template, lab or host uses."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the confirmation, or why the image cannot be deleted."""
        image = get_object_or_404(Image.objects.live().select_related("registry"), pk=pk)
        context = {
            "image": image,
            "refused": delete.refusal(image),
            "plan": delete.plan(image),
        }
        template = "image/delete_modal.html" if is_htmx(request) else "image/delete.html"
        return vary_on_htmx(render(request, template, context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the image and go back to the library."""
        get_object_or_404(Image.objects.live(), pk=pk)
        try:
            done = ImageCrud(request.user).delete(pk)
        except Conflict as error:
            return _done(request, error.message, ok=False)
        return _done(request, f"Image {done.image.reference} deleted")


class ImagePlatformView(RoleRequiredMixin, View):
    """Set the vendor and the OS / model of an image, or clear them."""

    def _render(self, request, image: Image, form: ImagePlatformForm, status: int = 200):
        """The dialog (htmx) or the page."""
        context = {"image": image, "form": form, "derived": form.derived}
        template = "image/platform_modal.html" if is_htmx(request) else "image/platform.html"
        return vary_on_htmx(render(request, template, context, status=status))

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the two fields, the derived values as placeholders."""
        image = get_object_or_404(Image.objects.live(), pk=pk)
        return self._render(request, image, ImageCrud(request.user).platform_form(image))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save and go back to the library."""
        image = get_object_or_404(Image.objects.live(), pk=pk)
        try:
            ImageCrud(request.user).set_platform(pk, request.POST)
        except Invalid as error:
            return self._render(request, image, error.form, status=422)
        return _done(request, f"Vendor and OS of {image.reference} saved")
