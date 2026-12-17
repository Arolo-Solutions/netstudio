"""REST endpoints of image administration (administrators), thin over ``actions.images``.

``GET /images`` and ``POST /images/pull`` live with the other reads in ``rest.py``; this module
holds the registries, the row actions of the Library and the chunked upload.
"""

from django.http import HttpRequest, HttpResponse

from apps.api.services.actions import images, uploads
from apps.api.views.base import ApiView, ok


class RegistryListView(ApiView):
    """``GET``, ``POST /images/registries``."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the registries, no secret."""
        return ok(images.list_registries(self.caller))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Declare a registry; the secret is taken, never returned."""
        return ok(images.create_registry(self.caller, self.json()), 201)


class RegistryView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /images/registries/<id>``."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, registry_id: int) -> HttpResponse:
        """Return the registry."""
        return ok(images.get_registry(self.caller, registry_id))

    def patch(self, request: HttpRequest, registry_id: int) -> HttpResponse:
        """Change the fields given."""
        return ok(images.update_registry(self.caller, registry_id, self.json()))

    def delete(self, request: HttpRequest, registry_id: int) -> HttpResponse:
        """Delete it; its images stay in the library."""
        return ok(images.delete_registry(self.caller, registry_id))


class RegistryTestView(ApiView):
    """``POST /images/registries/<id>/test``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, registry_id: int) -> HttpResponse:
        """Test the connection and record the result."""
        return ok(images.test_registry(self.caller, registry_id))


class RegistryRepositoriesView(ApiView):
    """``GET /images/registries/<id>/repositories?q=``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, registry_id: int) -> HttpResponse:
        """Search the repositories of the registry."""
        query = request.GET.get("q", "")
        return ok(images.registry_repositories(self.caller, registry_id, query))


class RegistryTagsView(ApiView):
    """``GET /images/registries/<id>/tags?repository=``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, registry_id: int) -> HttpResponse:
        """List the tags of a repository."""
        repository = request.GET.get("repository", "")
        return ok(images.registry_tags(self.caller, registry_id, repository))


class ImageView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /images/<id>``."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, image_id: int) -> HttpResponse:
        """Return the image with who uses it and where it is."""
        return ok(images.get_image(self.caller, image_id))

    def patch(self, request: HttpRequest, image_id: int) -> HttpResponse:
        """Set or clear its vendor and OS / model."""
        return ok(images.set_image_platform(self.caller, image_id, self.json()))

    def delete(self, request: HttpRequest, image_id: int) -> HttpResponse:
        """Delete it with its older copies (409 with the reason when refused)."""
        return ok(images.delete_image(self.caller, image_id))


class ImageCheckView(ApiView):
    """``POST /images/<id>/check``: check for an update now."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, image_id: int) -> HttpResponse:
        """Ask the registry and record the result."""
        return ok(images.check_image(self.caller, image_id))


class ImageRepullView(ApiView):
    """``POST /images/<id>/repull``: pull it again (202)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, image_id: int) -> HttpResponse:
        """Queue the pull; 202 with the new image and the operation."""
        return ok(images.repull_image(self.caller, image_id), 202)


class UploadListView(ApiView):
    """``POST /images/uploads``: start an upload, or resume the one of the same file."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> HttpResponse:
        """201 for a new upload, 200 for one resumed."""
        row, created = uploads.start_upload(self.caller, self.json())
        return ok(row, 201 if created else 200)


class UploadView(ApiView):
    """``GET``, ``DELETE /images/uploads/<id>``."""

    http_method_names = ["get", "delete"]

    def get(self, request: HttpRequest, upload_id: int) -> HttpResponse:
        """Return where the upload stands."""
        return ok(uploads.get_upload(self.caller, upload_id))

    def delete(self, request: HttpRequest, upload_id: int) -> HttpResponse:
        """Cancel it (409 once verified or being verified)."""
        return ok(uploads.cancel_upload(self.caller, upload_id))


class UploadChunkView(ApiView):
    """``PUT /images/uploads/<id>/chunk?offset=N``: one chunk, the raw bytes as the body."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, upload_id: int) -> HttpResponse:
        """Write the body at ``offset``, read from the stream; answer the new state."""
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        offset = request.GET.get("offset")
        return ok(uploads.write_chunk(self.caller, upload_id, offset, length, request))
