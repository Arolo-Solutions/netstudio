"""Image download by the daemon: ``GET /images/<id>/archive``."""

import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse

from apps.catalog.images.services.archive import archive_file
from apps.catalog.models import Image
from apps.daemonapi.views.base import DaemonView, error

#: Internal prefix Caddy serves the image store under; never reachable from outside.
ACCEL_PREFIX = "/_protected/images/"
#: Bytes read from the archive at a time when Django streams it.
BLOCK = 1024 * 1024
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_range(header: str, size: int) -> tuple[int, int] | None | bool:
    """Return the ``(start, end)`` (inclusive) of a single byte range ``header``.

    None means "send the whole file" (no header, or a form this view does not serve, such as
    several ranges: RFC 9110 lets a server ignore Range). False means unsatisfiable (416).
    """
    match = _RANGE.match(header.strip())
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        length = int(last)
        if length == 0:
            return False
        return max(size - length, 0), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or (last and int(last) < start):
        return False
    return start, end


def _read(path: Path, start: int, length: int) -> Iterator[bytes]:
    """Yield ``length`` bytes of ``path`` from ``start``, by blocks."""
    with path.open("rb") as file:
        file.seek(start)
        while length > 0:
            block = file.read(min(BLOCK, length))
            if not block:
                return
            length -= len(block)
            yield block


class ImageArchiveView(DaemonView):
    """``GET /images/<id>/archive``: the ``docker-archive`` of a ready image.

    Any enrolled daemon may download any ready image of the library: hosts get every image
    from NetStudio. Behind Caddy (``IMAGE_ACCEL_REDIRECT``), the answer is an
    ``X-Accel-Redirect`` and Caddy serves the file with Range support. Without Caddy (DEBUG),
    Django streams the file and serves a single ``Range`` itself, so a cut download resumes.
    """

    def get(self, request: HttpRequest, image_id: int) -> HttpResponse:
        """Answer the archive, a part of it, or 404 when the image has no archive."""
        image = Image.objects.filter(pk=image_id).first()
        path = archive_file(image) if image else None
        if path is None:
            return error(404, "image_not_found", "No archive for this image in the library.")
        return serve_file(request, path, image.archive_path, image.image_id or str(image.pk))


def serve_file(
    request: HttpRequest, path: Path, relative: str, tag: str, noun: str = "archive"
) -> HttpResponse:
    """Answer the file ``path`` of the image store (``relative`` to it) to a daemon.

    Behind Caddy (``IMAGE_ACCEL_REDIRECT``), an ``X-Accel-Redirect`` to the internal URL and
    Caddy serves the file with Range support. The name is percent-encoded: archives stored
    before they were named per row (``<pk>.tar``) and not renamed held a colon
    (``sha256:<hex>.tar``), which must never read as a scheme; Caddy decodes the path.
    Without Caddy (DEBUG), Django streams the file and serves a single ``Range`` itself (206,
    416 past the end, ``If-Range`` on its ETag ``"<tag>-<size>"``), so a cut download resumes.
    """
    if settings.IMAGE_ACCEL_REDIRECT:
        response = HttpResponse(status=200)
        response["X-Accel-Redirect"] = ACCEL_PREFIX + quote(relative)
        return response
    size = path.stat().st_size
    etag = f'"{tag}-{size}"'
    wanted = parse_range(request.headers.get("Range", ""), size)
    if_range = request.headers.get("If-Range")
    if if_range and if_range != etag:
        wanted = None
    if wanted is False:
        response = error(
            416,
            "range_not_satisfiable",
            f"The range is outside the {noun} ({size} bytes): download it again from 0.",
        )
        response["Content-Range"] = f"bytes */{size}"
        return response
    start, end = wanted if wanted else (0, size - 1)
    length = max(end - start + 1, 0)
    response = StreamingHttpResponse(
        _read(path, start, length),
        status=206 if wanted else 200,
        content_type="application/x-tar",
    )
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    response["ETag"] = etag
    if wanted:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    return response
