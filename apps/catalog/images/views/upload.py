"""Archive upload: the dialog and the JSON endpoints of the uploader.

- ``/images/uploads/``: GET opens the dialog (``#modal-container`` through htmx, a full page
  when opened directly); POST ``{"filename", "size_bytes"}`` creates the upload, or returns
  the one of the same file still receiving, so it resumes. ``"purpose": "vendor_file"`` is the
  vendor disk image of a build: hashed, not added to the library.
- ``/images/uploads/<id>``: GET returns the state (``received_bytes``, ``status``); DELETE
  cancels an upload that is receiving or failed. Through htmx ("Discard" on an unfinished
  upload) DELETE answers the list of the unfinished uploads left, with a toast.
- ``/images/uploads/<id>/status``: the status of an upload the server has whole (HTMX
  partial ``image/partials/upload_status.html``): verifying (asks for itself every 2 s), added
  to the library, already there, a vendor file received, or refused. With ``?announce=1`` the
  answer that settles it sends the toast and ``image-added`` (the library table reloads) or
  ``vendor-upload-ready`` (the build dialog takes the file), and is a 286 (polling stops).
- ``/images/uploads/<id>/chunk?offset=N``: PUT writes one chunk (raw body). A wrong offset or
  an upload no longer receiving answers 409 with the state, from which the uploader resyncs.

The other endpoints answer JSON for ``static/js/upload.js``: file slicing needs JavaScript, the
justified exception to the HTMX-first rule of the UI. An upload that no longer exists (cancelled, or
purged after 24 h without a chunk) is a JSON 404 too, not the HTML page of Django.
"""

import json

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.catalog.images.services import upload as service
from apps.catalog.images.services.upload_crud import GONE, UploadCrud
from apps.catalog.models import ImageUpload
from apps.core.errors import Conflict, DomainError, NotFound
from apps.core.htmx import hx_notify, hx_trigger, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _error(
    message: str, status: int = 400, state: dict | None = None, retry: bool = False
) -> JsonResponse:
    """A JSON error for the uploader, with the upload ``state`` when there is one.

    ``retry`` tells the uploader to send the same chunk again rather than stop.
    """
    body = {"error": message, "retry": retry}
    if state:
        body.update({key: value for key, value in state.items() if key != "retry"})
    return JsonResponse(body, status=status)


def _domain_error(error: DomainError) -> JsonResponse:
    """The JSON error of a refusal of ``UploadCrud``, as the uploader reads it."""
    state = error.details if isinstance(error.details, dict) else None
    retry = bool(state and state.get("retry"))
    return _error(error.message, error.status, state, retry)


def _gone() -> JsonResponse:
    """The JSON 404 of an upload that no longer exists."""
    return _error(GONE, 404)


class UploadView(RoleRequiredMixin, View):
    """Upload dialog (administrators) and creation of an upload."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the dialog through htmx, the upload page otherwise."""
        context = {
            "max_gb": service.MAX_SIZE // 1024**3,
            "unfinished_uploads": service.unfinished_uploads(request.user),
        }
        template = "image/upload_modal.html" if is_htmx(request) else "image/upload.html"
        return vary_on_htmx(render(request, template, context))

    def post(self, request: HttpRequest) -> JsonResponse:
        """Create the upload of the announced file, or resume the one already receiving."""
        try:
            data = json.loads(request.body or b"{}")
            filename = str(data.get("filename", ""))
            size = int(data.get("size_bytes", 0))
            purpose = str(data.get("purpose") or ImageUpload.Purpose.ARCHIVE)
        except ValueError, TypeError, AttributeError:
            return _error("Send the file name and its size as JSON.")
        try:
            upload, created = UploadCrud(request.user).start(
                {"filename": filename, "size_bytes": size, "purpose": purpose}
            )
        except DomainError as error:
            return _error(error.message)
        return JsonResponse(upload.as_state(), status=201 if created else 200)


class UploadDetailView(RoleRequiredMixin, View):
    """State of an upload, for the uploader to resume or follow the verification."""

    def get(self, request: HttpRequest, pk: int) -> JsonResponse:
        """Return the upload state."""
        try:
            return JsonResponse(UploadCrud(request.user).get(pk).as_state())
        except NotFound:
            return _gone()

    def delete(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Cancel an upload that is receiving or failed; through htmx, answer the list of the
        unfinished uploads left (one already gone counts as discarded)."""
        upload = ImageUpload.objects.filter(pk=pk).first()
        purpose = upload.purpose if upload else ImageUpload.Purpose.ARCHIVE
        try:
            UploadCrud(request.user).cancel(pk)
        except NotFound:
            if not is_htmx(request):
                return _gone()
        except Conflict as error:
            if is_htmx(request):
                return hx_notify(
                    HttpResponse(status=204), "The upload could not be discarded", "error"
                )
            return _domain_error(error)
        if not is_htmx(request):
            return HttpResponse(status=204)
        context = {
            "unfinished_uploads": service.unfinished_uploads(request.user, purpose),
            "in_dialog": bool(request.GET.get("in_dialog")),
        }
        response = render(request, "image/partials/unfinished_uploads.html", context)
        return vary_on_htmx(hx_notify(response, "Unfinished upload discarded"))


#: Answer of the status that settles an upload: htmx swaps it and stops polling.
STOP_POLLING = 286


def status_context(upload: ImageUpload | None) -> dict:
    """Return what the status box of ``upload`` shows once the server has the whole file.

    ``final``: verified (added, already in the library, a vendor file hashed) or refused;
    until then the box asks for itself again. ``None`` is an upload gone meanwhile.
    """
    if upload is None:
        return {"upload": None, "final": True, "error": GONE}
    vendor = upload.purpose == ImageUpload.Purpose.VENDOR_FILE
    context = {"upload": upload, "final": upload.status != ImageUpload.Status.VERIFYING}
    if upload.status == ImageUpload.Status.FAILED:
        context["error"] = upload.status_message or "The archive was refused."
    elif upload.status == ImageUpload.Status.VERIFYING:
        context["text"] = (
            "File received. Computing its SHA-256."
            if vendor
            else "Archive received. Reading its name and tag, then adding it to the library."
        )
    elif vendor:
        context["text"] = f"Received, SHA-256 {upload.sha256[:16]}. Selected for the build."
    else:
        state = upload.as_state()
        context["text"] = (
            f"{state['image']} is already in the library (same tag and image id): "
            "nothing was added."
            if state["already_in_library"]
            else f"Added to the library as {state['image']}."
        )
    return context


def announce(response: HttpResponse, upload: ImageUpload | None) -> HttpResponse:
    """Add to ``response`` the toast and the event of a settled ``upload``: ``image-added``
    (the library table reloads), ``vendor-upload-ready`` ``{id}`` (the build dialog takes it)."""
    if upload is None or upload.status == ImageUpload.Status.FAILED:
        name = upload.filename if upload else "the file"
        return hx_notify(response, f"Upload of {name} failed", "error")
    if upload.purpose == ImageUpload.Purpose.VENDOR_FILE:
        hx_notify(response, f"Vendor file received: {upload.filename}")
        return hx_trigger(response, "vendor-upload-ready", {"id": upload.pk})
    state = upload.as_state()
    if state["already_in_library"]:
        hx_notify(response, f"{state['image']} is already in the library: nothing was added")
    else:
        hx_notify(response, f"Image added to the library: {state['image']}")
    return hx_trigger(response, "image-added")


class UploadStatusView(RoleRequiredMixin, View):
    """``GET /images/uploads/<id>/status``: the status box of an upload the server has whole."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the box; with ``?announce=1``, a settled upload sends its toast and event."""
        if not is_htmx(request):
            return vary_on_htmx(redirect("images:list"))
        upload = ImageUpload.objects.filter(pk=pk).select_related("image").first()
        context = status_context(upload)
        context["announce"] = bool(request.GET.get("announce"))
        response = render(request, "image/partials/upload_status.html", context)
        if context["final"] and context["announce"]:
            response.status_code = STOP_POLLING
            announce(response, upload)
        return vary_on_htmx(response)


class UploadChunkView(RoleRequiredMixin, View):
    """One chunk of an upload, read from the request stream."""

    def put(self, request: HttpRequest, pk: int) -> JsonResponse:
        """Write the body at ``offset``; answer the new state."""
        crud = UploadCrud(request.user)
        try:
            upload = crud.get(pk)
        except NotFound:
            return _gone()
        try:
            offset = int(request.GET.get("offset", ""))
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            return _error("Send the chunk offset and its Content-Length.", 400, upload.as_state())
        try:
            upload = crud.write_chunk(pk, offset, length, request)
        except NotFound:
            return _gone()
        except DomainError as error:
            return _domain_error(error)
        return JsonResponse(upload.as_state())
