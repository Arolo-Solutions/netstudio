"""The upload of a file in chunks, once, for the uploader of the Images page and the build
dialog (``static/js/upload.js``) and for the REST API.

The protocol, the same for both:

1. ``start``: the file name, its size and its ``purpose`` (``archive``: a ``docker save``
   archive for the library; ``vendor_file``: the vendor disk image of a build). The answer is
   the upload with its ``chunk_size``; an upload of the same file by the same user still
   receiving is returned as is, so a cut upload resumes at ``received_bytes``.
2. ``write_chunk``: the bytes from ``received_bytes`` on, ``chunk_size`` at most a request, in
   order. A wrong offset is a conflict that carries the state to resume from; a chunk cut on
   the way is refused with ``retry``: send it again.
3. Once the last byte is in, the server verifies the file on its own (``verifying``): an
   archive is read (name, tag, image id) and added to the library, a vendor file is hashed
   (``sha256``). ``get`` tells when it is ``done`` or ``failed``.

``UploadCrud(user)`` is for administrators. An upload is one of these two purposes: the archive
a build host sends back (``build_output``) goes through the daemon API only.
"""

from collections.abc import Mapping
from typing import BinaryIO

from apps.catalog.images.services import upload as service
from apps.catalog.models import ImageUpload
from apps.core.errors import BadRequest, Conflict, Forbidden, Invalid, NotFound
from apps.labs.services.access import is_administrator

#: What a user uploads: an archive for the library, or the vendor file of a build.
PURPOSES = (ImageUpload.Purpose.ARCHIVE, ImageUpload.Purpose.VENDOR_FILE)
#: The message of an upload that no longer exists.
GONE = "This upload no longer exists (cancelled, or deleted after 24 h without data): start again."


class UploadCrud:
    """What ``user`` may do on uploads (administrators)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _admin(self) -> None:
        """Refuse anyone but an administrator (403 ``admin_only``)."""
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")

    def start(self, data: Mapping) -> tuple[ImageUpload, bool]:
        """Start the upload of ``filename`` of ``size_bytes`` for ``purpose`` (default
        ``archive``), or return the one of the same file still receiving; and whether it is new.
        A name or a size refused (extension, empty, over the limit) is ``Invalid``."""
        self._admin()
        filename, size, purpose = data.get("filename"), data.get("size_bytes"), data.get("purpose")
        if not isinstance(filename, str):
            raise BadRequest("filename must be a string.")
        if isinstance(size, bool) or not isinstance(size, int):
            raise BadRequest("size_bytes must be a whole number.")
        purpose = purpose or ImageUpload.Purpose.ARCHIVE
        if purpose not in PURPOSES:
            raise BadRequest(f"purpose must be {' or '.join(PURPOSES)}.")
        try:
            return service.start_upload(filename, size, self.user, purpose)
        except service.UploadError as error:
            raise Invalid(str(error)) from None

    def get(self, upload_id) -> ImageUpload:
        """Return upload ``upload_id`` (404 when it is gone, or not one a user uploads)."""
        self._admin()
        try:
            pk = int(upload_id)
        except TypeError, ValueError:
            raise NotFound(GONE) from None
        upload = (
            ImageUpload.objects.filter(pk=pk, purpose__in=PURPOSES).select_related("image").first()
        )
        if upload is None:
            raise NotFound(GONE)
        return upload

    def write_chunk(self, upload_id, offset, length: int, stream: BinaryIO) -> ImageUpload:
        """Write the chunk of ``length`` bytes read from ``stream`` at ``offset``.

        409 ``conflict`` when the server expects another offset or no longer receives (the
        details hold the state to resume from); 400 ``chunk_incomplete`` with ``retry`` when
        the chunk was cut (send it again); 400 for a bad offset or length.
        """
        upload = self.get(upload_id)
        try:
            offset = int(offset)
        except TypeError, ValueError:
            raise BadRequest("Send the chunk offset (?offset=) and its Content-Length.") from None
        try:
            return service.write_chunk(upload.pk, offset, length, stream)
        except ImageUpload.DoesNotExist:  # purged between the lookup and the row lock
            raise NotFound(GONE) from None
        except service.UploadConflict as error:
            raise Conflict(
                "The server expects another offset.", details=_state(error.args[0])
            ) from None
        except service.ChunkIncomplete as error:
            raise BadRequest(
                "The chunk was cut: send it again.",
                code="chunk_incomplete",
                details={**_state(error.args[0]), "retry": True},
            ) from None
        except service.UploadError as error:
            upload.refresh_from_db()
            raise BadRequest(str(error), details=_state(upload)) from None

    def cancel(self, upload_id) -> ImageUpload:
        """Cancel an upload that is receiving or failed, with its partial file; 409 once it is
        being verified or done."""
        upload = self.get(upload_id)
        try:
            service.cancel_upload(upload)
        except ImageUpload.DoesNotExist:
            raise NotFound(GONE) from None
        except service.UploadConflict:
            upload.refresh_from_db()
            raise Conflict(
                "This upload can no longer be cancelled.", details=_state(upload)
            ) from None
        return upload

    def unfinished(self, purpose: str = ImageUpload.Purpose.ARCHIVE) -> list[ImageUpload]:
        """Return the uploads of the user cut while receiving, that the same file resumes."""
        self._admin()
        return service.unfinished_uploads(self.user, purpose)


def _state(upload: ImageUpload) -> dict:
    """The state of ``upload`` the uploader resumes from."""
    return upload.as_state()
