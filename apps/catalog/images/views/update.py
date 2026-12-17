"""Update check and "Pull again" of a library image.

- ``POST /images/<id>/check``: checks the tag in the registry now. Through htmx it answers with
  the library table (the toolbar values come in the POST, so the filters are kept) and a toast;
  without htmx, a message and the Library tab.
- ``/images/<id>/repull``: the "Pull again" dialog in ``#modal-container`` (a full page when
  opened directly); its POST queues the pull and goes back to the library, like the pull dialog.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.images.services import update
from apps.catalog.images.services.crud import ImageCrud
from apps.catalog.images.views.library import library_context, table_response
from apps.catalog.models import Image
from apps.core.errors import Conflict
from apps.core.htmx import hx_notify, hx_redirect, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _library_url() -> str:
    """URL of the Library tab."""
    return reverse("images:list") + "?tab=library"


def _image(pk: int) -> Image:
    """The image ``pk``, with its registry."""
    return get_object_or_404(Image.objects.select_related("registry"), pk=pk)


class ImageCheckView(RoleRequiredMixin, View):
    """Check one image for an update now (administrators)."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Run the check, then refresh the table with a toast (htmx) or redirect."""
        image = _image(pk)
        try:
            result = ImageCrud(request.user).check(pk)
        except Conflict as error:
            result = update.CheckResult(image, False, message=error.message)
        reference = result.image.reference
        if not result.ok:
            message, ok = f"{reference}: {result.message}", False
        elif result.update_available:
            message, ok = f"{reference}: update available in the registry", True
        else:
            message, ok = f"{reference}: up to date with the registry", True
        if not is_htmx(request):
            (messages.success if ok else messages.error)(request, message)
            return redirect(_library_url())
        response = table_response(request, library_context(request))
        hx_notify(response, message, "success" if ok else "error")
        return vary_on_htmx(response)


class ImageRepullView(RoleRequiredMixin, View):
    """The Pull again dialog: what changed in the registry, who uses the image, then the pull."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the dialog (htmx) or the page."""
        image = _image(pk)
        context = {
            "image": image,
            "usage": update.usage(image.reference),
            "can_repull": update.is_checkable(image),
        }
        template = "image/repull_modal.html" if is_htmx(request) else "image/repull.html"
        return vary_on_htmx(render(request, template, context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Queue the pull and go back to the library, or say why it cannot start."""
        image = _image(pk)
        try:
            ImageCrud(request.user).repull(pk)
        except Conflict as error:
            message = error.message
            if is_htmx(request):
                return vary_on_htmx(hx_notify(HttpResponse(status=409), message, "error"))
            messages.error(request, message)
            return redirect(_library_url())
        messages.success(request, f"Pull started: {image.reference}")
        return hx_redirect(_library_url()) if is_htmx(request) else redirect(_library_url())
