"""The tar of a volume during a lab move.

- ``POST /volume-archives/<id>`` ``{"size_bytes": n}``: the source host starts (or resumes)
  the upload of the tar; answers its state (``received_bytes``, ``chunk_size``).
- ``PUT /volume-archives/<id>?offset=N``: one chunk (raw body, at most ``chunk_size``); 409
  with the state when the offset is not ``received_bytes``.
- ``GET /volume-archives/<id>``: the target host downloads the received tar, served like an
  image archive (X-Accel behind Caddy, Range support).

Only the daemon of the source host while it holds the ``volume.export`` job of the archive, and
the daemon of the target host while it holds the ``volume.import`` job, reach it: any other
call is a 404 ``archive_not_found``.
"""

from django.http import HttpRequest, HttpResponse, JsonResponse

from apps.daemonapi.payloads import BadPayload
from apps.daemonapi.views.base import DaemonView, error
from apps.daemonapi.views.images import serve_file
from apps.labs.models import VolumeArchive
from apps.labs.services import volume_archives as archives


def _not_found() -> JsonResponse:
    """The answer for an archive this daemon does not move now."""
    return error(404, "archive_not_found", "No volume move of this host holds this archive.")


class VolumeArchiveView(DaemonView):
    """``POST``, ``PUT`` and ``GET /volume-archives/<id>``."""

    def post(self, request: HttpRequest, archive_id: int) -> JsonResponse:
        """Start the upload of the tar, or return the one under way."""
        archive = archives.held_for_export(self.host, archive_id)
        if archive is None:
            return _not_found()
        size = self.read_json().get("size_bytes")
        if not isinstance(size, int) or isinstance(size, bool):
            raise BadPayload("size_bytes must be an integer.")
        try:
            archive, started = archives.start_upload(archive, size)
        except VolumeArchive.DoesNotExist:
            return _not_found()  # the move ended meanwhile
        except archives.ArchiveError as exc:
            raise BadPayload(str(exc)) from None
        return JsonResponse(archive.daemon_state(), status=201 if started else 200)

    def put(self, request: HttpRequest, archive_id: int) -> JsonResponse:
        """Write one chunk at ``offset``; answer the new state."""
        archive = archives.held_for_export(self.host, archive_id)
        if archive is None:
            return _not_found()
        try:
            offset = int(request.GET.get("offset", ""))
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise BadPayload("Send the chunk offset and its Content-Length.") from None
        try:
            archive = archives.write_chunk(archive.pk, offset, length, request)
        except VolumeArchive.DoesNotExist:
            return _not_found()
        except archives.ArchiveConflict as exc:
            return JsonResponse(
                {
                    "code": "offset_conflict",
                    "message": "Send the chunk at received_bytes.",
                    **exc.args[0].daemon_state(),
                },
                status=409,
            )
        except archives.ChunkIncomplete:
            return error(400, "chunk_incomplete", "The chunk was cut: send it again.")
        except archives.ArchiveError as exc:
            raise BadPayload(str(exc)) from None
        return JsonResponse(archive.daemon_state())

    def get(self, request: HttpRequest, archive_id: int) -> HttpResponse:
        """Answer the received tar."""
        archive = archives.held_for_import(self.host, archive_id)
        path = archives.archive_file(archive) if archive else None
        if path is None or not path.is_file():
            return _not_found()
        return serve_file(request, path, archive.temp_path, f"volume-{archive.pk}")
