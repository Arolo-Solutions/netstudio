"""REST endpoints of image builds (administrators), thin over ``actions.builds``: the build
sources and the builds of the Builds tab."""

from django.http import HttpRequest, HttpResponse

from apps.api.services.actions import builds
from apps.api.views.base import ApiView, ok, paginate


class BuildSourceListView(ApiView):
    """``GET``, ``POST /images/build-sources``."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the sources, no secret."""
        return ok(builds.list_sources(self.caller))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Add a source; the token is taken, never returned."""
        return ok(builds.create_source(self.caller, self.json(required=False)), 201)


class BuildSourceView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /images/build-sources/<id>``."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Return the source."""
        return ok(builds.get_source(self.caller, source_id))

    def patch(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Change the fields given."""
        return ok(builds.update_source(self.caller, source_id, self.json()))

    def delete(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Delete it with its cache (409 while a build of it runs)."""
        return ok(builds.delete_source(self.caller, source_id))


class BuildSourceScanView(ApiView):
    """``POST /images/build-sources/<id>/scan``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Fetch the branch or tag and list the recipes again."""
        return ok(builds.scan_source(self.caller, source_id))


class BuildSourceRefsView(ApiView):
    """``GET /images/build-sources/<id>/refs?fresh=1``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Return the branches and the tags of the repository."""
        fresh = request.GET.get("fresh", "") in ("1", "true")
        return ok(builds.source_refs(self.caller, source_id, fresh))


class BuildSourceRecipesView(ApiView):
    """``GET /images/build-sources/<id>/recipes``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, source_id: int) -> HttpResponse:
        """Return the recipes at the scanned commit."""
        return ok(builds.source_recipes(self.caller, source_id))


class VendorFileListView(ApiView):
    """``GET /images/builds/vendor-files``: the vendor files ready for a build."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the files."""
        return ok(builds.vendor_files(self.caller))


class VendorFileView(ApiView):
    """``DELETE /images/builds/vendor-files/<id>``."""

    http_method_names = ["delete"]

    def delete(self, request: HttpRequest, upload_id: int) -> HttpResponse:
        """Delete it (409 while a running build uses it)."""
        return ok(builds.delete_vendor_file(self.caller, upload_id))


class BuildListView(ApiView):
    """``GET /images/builds`` (paged), ``POST`` (start one, 202)."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the builds, newest first."""
        return ok(paginate(request, builds.build_rows(self.caller), builds.build_row))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Queue the build; 202 with the build and its operation."""
        return ok(builds.start_build(self.caller, self.json()), 202)


class BuildView(ApiView):
    """``GET /images/builds/<id>``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, build_id: int) -> HttpResponse:
        """Return the build and its operation."""
        return ok(builds.get_build(self.caller, build_id))


class BuildCancelView(ApiView):
    """``POST /images/builds/<id>/cancel``."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, build_id: int) -> HttpResponse:
        """Cancel it (409 once the image is in the library)."""
        return ok(builds.cancel_build(self.caller, build_id))
