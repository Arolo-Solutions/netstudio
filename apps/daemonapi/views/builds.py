"""Files of an image build for the daemon of the build host (the "Build" job).

- ``GET /builds/<id>/recipe``: the recipe repository at the build commit (``git archive``).
- ``GET /builds/<id>/vendor-file``: the vendor disk image (or zip) uploaded for the build.
  Both are served like image archives: X-Accel behind Caddy, Range support (resume).
- ``POST /builds/<id>/archive`` ``{"size_bytes": n}``: starts (or resumes) the upload of the
  built archive; answers its state (``received_bytes``, ``chunk_size``).
- ``PUT /builds/<id>/archive?offset=N``: one chunk of the archive (raw body, at most
  ``chunk_size``); 409 with the state when the offset is not ``received_bytes``.

Only the daemon of the build host, while it holds the ``image.build`` job, reaches a build:
any other call is a 404 ``build_not_found``.
"""

from django.http import HttpRequest, HttpResponse, JsonResponse

from apps.catalog.images.services import build as builds
from apps.catalog.images.services import upload as uploads
from apps.catalog.models import ImageBuild, ImageUpload
from apps.daemonapi.payloads import BadPayload
from apps.daemonapi.views.base import DaemonView, error
from apps.daemonapi.views.images import serve_file


def _not_found() -> JsonResponse:
    """The answer for a build this daemon does not run now."""
    return error(404, "build_not_found", "No build of this host is running with this id.")


class BuildView(DaemonView):
    """Base of the build endpoints: the build of ``build_id`` held by this host."""

    def held(self, build_id: int) -> ImageBuild | None:
        """The build, when this host holds its job."""
        return builds.held_build(self.host, build_id)


class BuildRecipeView(BuildView):
    """``GET /builds/<id>/recipe``."""

    def get(self, request: HttpRequest, build_id: int) -> HttpResponse:
        """Answer the recipe repository archive."""
        build = self.held(build_id)
        path = builds.recipe_archive(build) if build else None
        if path is None or not path.is_file():
            return _not_found()
        relative = f"{builds.BUILDS_DIR}/{build.pk}/{builds.RECIPE_ARCHIVE}"
        return serve_file(request, path, relative, f"recipe-{build.commit[:12]}")


class BuildVendorFileView(BuildView):
    """``GET /builds/<id>/vendor-file``."""

    def get(self, request: HttpRequest, build_id: int) -> HttpResponse:
        """Answer the vendor file."""
        build = self.held(build_id)
        path = builds.vendor_path(build) if build else None
        if path is None:
            return _not_found()
        return serve_file(
            request,
            path,
            build.vendor_upload.temp_path,
            f"vendor-{build.vendor_sha256[:12]}",
            noun="file",
        )


class BuildArchiveView(BuildView):
    """``POST`` and ``PUT /builds/<id>/archive``: the built archive, in chunks."""

    def post(self, request: HttpRequest, build_id: int) -> JsonResponse:
        """Start the upload of the archive, or return the one already receiving."""
        build = self.held(build_id)
        if build is None:
            return _not_found()
        size = self.read_json().get("size_bytes")
        if not isinstance(size, int) or isinstance(size, bool):
            raise BadPayload("size_bytes must be an integer.")
        try:
            upload, created = builds.start_output(build, size)
        except uploads.UploadError as exc:
            raise BadPayload(str(exc)) from None
        return JsonResponse(upload.daemon_state(), status=201 if created else 200)

    def put(self, request: HttpRequest, build_id: int) -> JsonResponse:
        """Write one chunk at ``offset``; answer the new state."""
        build = self.held(build_id)
        upload = build.output_upload if build else None
        if upload is None:
            return _not_found()
        try:
            offset = int(request.GET.get("offset", ""))
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise BadPayload("Send the chunk offset and its Content-Length.") from None
        try:
            upload = uploads.write_chunk(upload.pk, offset, length, request)
        except ImageUpload.DoesNotExist:
            return _not_found()
        except uploads.UploadConflict as exc:
            return JsonResponse(
                {
                    "code": "offset_conflict",
                    "message": "Send the chunk at received_bytes.",
                    **exc.args[0].daemon_state(),
                },
                status=409,
            )
        except uploads.ChunkIncomplete:
            return error(400, "chunk_incomplete", "The chunk was cut: send it again.")
        except uploads.UploadError as exc:
            raise BadPayload(str(exc)) from None
        return JsonResponse(upload.daemon_state())
