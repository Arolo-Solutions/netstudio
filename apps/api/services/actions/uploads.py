"""The chunked upload of an image archive or a vendor file (administrators), through
``UploadCrud``, the service of the uploader of the Images page: start, send the chunks in
order, follow the verification, cancel. No MCP tool uploads: a file of gigabytes is not sent
through tool arguments."""

from typing import BinaryIO

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.catalog.images.services import activity
from apps.catalog.images.services.upload_crud import UploadCrud
from apps.catalog.models import ImageUpload


def upload_row(upload: ImageUpload) -> dict:
    """Return an upload as the uploader follows it: what is received, the chunk size, the
    status, the SHA-256 of a vendor file, the image an archive added, and the operation of the
    verification of an archive while it runs."""
    operation = activity.upload_operation(upload.pk)
    return {
        **upload.as_state(),
        "image_id": upload.image_id,
        "operation": serialize.operation_row(operation) if operation is not None else None,
    }


def start_upload(caller: Caller, data: dict) -> tuple[dict, bool]:
    """Start an upload (``filename``, ``size_bytes``, ``purpose``), or resume the one of the
    same file still receiving; returns it and whether it is new."""
    caller.require_write()
    upload, created = UploadCrud(caller.user).start(data)
    return upload_row(upload), created


def get_upload(caller: Caller, upload_id) -> dict:
    """Return where an upload stands."""
    return upload_row(UploadCrud(caller.user).get(upload_id))


def write_chunk(caller: Caller, upload_id, offset, length: int, stream: BinaryIO) -> dict:
    """Write one chunk of an upload at ``offset``; returns the new state."""
    caller.require_write()
    return upload_row(UploadCrud(caller.user).write_chunk(upload_id, offset, length, stream))


def cancel_upload(caller: Caller, upload_id) -> dict:
    """Cancel an upload that is receiving or failed, with its partial file."""
    caller.require_write()
    upload = UploadCrud(caller.user).cancel(upload_id)
    return {"cancelled": upload.filename}
