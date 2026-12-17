"""Builds tab: build sources and image builds.

- ``/images/build-sources/new``, ``.../<id>/edit``, ``.../<id>/delete``: the source dialogs, as
  for registries (a successful HTMX POST answers with the Builds pane out of band, plus
  ``close-modal`` and ``notify``; a full page and a redirect without htmx).
- ``/images/build-sources/<id>/scan``: fetch the ref and list the recipes again.
- ``/images/builds/new``: the "Build an image" dialog; POST starts the build.
- ``/images/builds/fields``: the fields of the dialog re-rendered as they are filled.
- ``/images/vendor-files/<id>/delete``: delete a vendor file kept in the store.
"""

from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.images.forms import BuildForm, BuildSourceForm
from apps.catalog.images.services import build as builds
from apps.catalog.images.services import build_sources
from apps.catalog.images.services import upload as uploads
from apps.catalog.images.services.build_crud import BuildCrud, BuildSourceCrud, SavedBuildSource
from apps.catalog.models import BuildSource, ImageBuild, ImageUpload
from apps.core.errors import Conflict, Invalid, NotFound
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.gitsync.services.errors import GitError
from apps.gitsync.services.keys import host_fingerprint
from apps.gitsync.services.urls import web_page, web_url
from apps.operations.services.activity import log_lines, operation_steps

#: Builds listed in the tab.
RECENT_BUILDS = 15


def builds_context() -> dict:
    """Context of the Builds tab: sources and the recent builds with their steps."""
    recent = list(
        ImageBuild.objects.select_related("host", "operation", "image", "source", "created_by")[
            :RECENT_BUILDS
        ]
    )
    for build in recent:
        build.steps = operation_steps(build.operation) if build.operation_id else []
        build.log_lines = log_lines(build.operation.log) if build.operation_id else []
    return {
        "sources": BuildSource.objects.all(),
        "builds": recent,
        "vendor_files": vendor_file_rows(),
        "has_active_build": any(build.is_active for build in recent),
        "build_count": ImageBuild.objects.count(),
    }


def vendor_file_rows() -> list[ImageUpload]:
    """The vendor files in the store, newest first, each with ``kept_by`` (the builds that keep
    it) and ``in_use`` (a build running uses it: it cannot be deleted)."""
    files = builds.vendor_files()
    used = ImageBuild.objects.filter(vendor_upload__in=files).order_by("-created_at")
    for upload in files:
        mine = [build for build in used if build.vendor_upload_id == upload.pk]
        upload.kept_by = [build for build in mine if build.keep_vendor_file]
        upload.in_use = any(build.is_active for build in mine)
        upload.build_count = len(mine)
    return files


def _tab_url() -> str:
    """URL of the Builds tab."""
    return reverse("images:list") + "?tab=builds"


def _done(request: HttpRequest, message: str, ok: bool = True) -> HttpResponse:
    """Answer a successful POST: the Builds pane out of band and a toast, or a redirect."""
    if not is_htmx(request):
        (messages.success if ok else messages.error)(request, message)
        return redirect(_tab_url())
    response = render(request, "image_build/partials/oob_pane.html", builds_context())
    return end_with_swap(response, message, "success" if ok else "error")


def _form_response(
    request: HttpRequest, form: BuildSourceForm, source: BuildSource | None, status: int = 200
) -> HttpResponse:
    """Render the source dialog (htmx) or the source page."""
    fingerprint = host_fingerprint(source.host_key) if source and source.host_key else ("", "")
    context = {"form": form, "source": source, "fingerprint": fingerprint}
    template = "build_source/form_modal.html" if is_htmx(request) else "build_source/form.html"
    return vary_on_htmx(render(request, template, context, status=status))


def _saved(request: HttpRequest, saved: SavedBuildSource, verb: str) -> HttpResponse:
    """After a save by ``BuildSourceCrud``: a new SSH source got its key (no scan before it is
    on the repository); another one was scanned only when the administrator confirmed the
    branch."""
    source = saved.source
    if saved.key_generated:
        return _done(
            request,
            f"Build source {source.name} {verb}: add its public key on the repository as a "
            "read-only deploy key, then scan it",
        )
    if saved.scan_error:
        return _done(
            request,
            f"Build source {source.name} {verb}, but the scan failed: {saved.scan_error}",
            ok=False,
        )
    if saved.scanned is None:
        return _done(
            request,
            f"Build source {source.name} {verb}, not scanned: check the branch {source.ref}, "
            "then scan it",
        )
    return _done(
        request,
        f"Build source {source.name} {verb}: {len(saved.scanned)} recipes at {source.short_commit}",
    )


class BuildSourceCreateView(RoleRequiredMixin, View):
    """Add a build source (default: the upstream vrnetlab)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the form."""
        return _form_response(request, BuildSourceForm(), None)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save and scan the source, or show the errors."""
        try:
            saved = BuildSourceCrud(request.user).create(request.POST)
        except Invalid as error:
            return _form_response(request, error.form, None, status=422)
        return _saved(request, saved, "added")


class BuildSourceEditView(RoleRequiredMixin, View):
    """Edit a build source; an empty token keeps the stored one."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form, without the token."""
        source = get_object_or_404(BuildSource, pk=pk)
        return _form_response(request, BuildSourceForm(instance=source), source)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save and scan again, or show the errors."""
        source = get_object_or_404(BuildSource, pk=pk)
        try:
            saved = BuildSourceCrud(request.user).update(pk, request.POST)
        except Invalid as error:
            return _form_response(request, error.form, source, status=422)
        return _saved(request, saved, "saved")


class BuildSourceScanView(RoleRequiredMixin, View):
    """Fetch the ref again and list its recipes."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Scan, then refresh the pane."""
        get_object_or_404(BuildSource, pk=pk)
        try:
            source = BuildSourceCrud(request.user).scan(pk)
        except Conflict as error:
            return _done(request, error.message, ok=False)
        recipes = source.recipes or []
        return _done(request, f"{source.name}: {len(recipes)} recipes at {source.short_commit}")


class BuildSourceRefsView(RoleRequiredMixin, View):
    """``GET /images/build-sources/<pk>/refs``: the branches and tags of the source, as the
    options of the "Branch or tag" field (loaded after the edit page, git may take seconds);
    ``?fresh=1`` asks the repository again."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the list, or why the repository cannot be read."""
        source = get_object_or_404(BuildSource, pk=pk)
        error, branches, tags = "", [], []
        try:
            branches, tags = build_sources.list_refs(source, fresh=bool(request.GET.get("fresh")))
        except GitError as exc:
            error = str(exc)
        context = {"source": source, "branches": branches, "tags": tags, "error": error}
        return render(request, "build_source/partials/refs.html", context)


class BuildSourceDeleteView(RoleRequiredMixin, View):
    """Delete a build source; its builds keep the URL and the commit they used."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation."""
        source = get_object_or_404(BuildSource, pk=pk)
        template = (
            "build_source/delete_modal.html"
            if is_htmx(request)
            else "build_source/confirm_delete.html"
        )
        return vary_on_htmx(render(request, template, {"source": source}))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the source and its cache repository."""
        get_object_or_404(BuildSource, pk=pk)
        try:
            name = BuildSourceCrud(request.user).delete(pk)
        except Conflict as error:
            return _done(request, error.message, ok=False)
        return _done(request, f"Build source {name} deleted")


#: Fields of the dialog under "Advanced", opened when one of them has an error or a value.
ADVANCED_FIELDS = ("disk_filename", "push_registry", "push_reference")


def _advanced_open(request: HttpRequest, form: BuildForm) -> bool:
    """True when the "Advanced" part of the dialog shows open: it was open before the fields
    were drawn again, a registry is chosen, or one of its fields has an error."""
    if request.POST.get("advanced") == "on" or form["push_registry"].value():
        return True
    return form.is_bound and any(name in form.errors for name in ADVANCED_FIELDS)


def _git_links(source: BuildSource | None, recipe, previous: str) -> dict[str, str]:
    """Web pages of the source repository for the dialog: the branch, the recipe folder and
    the commit scanned, the changes since the last build. Empty without a web page."""
    if source is None or not source.commit:
        return {}
    url = source.url
    links = {
        "repo": web_page(url, "tree", source.ref),
        "commit": web_page(url, "commit", source.commit),
        "recipe": web_page(url, "tree", source.commit, recipe.path) if recipe else "",
        "compare": web_page(url, "compare", previous, source.commit) if previous else "",
    }
    links["repo_name"] = web_url(url).removeprefix("https://")
    return {key: value for key, value in links.items() if value}


def _build_context(request: HttpRequest, form: BuildForm, error: str = "") -> dict:
    """Context of the build dialog: the form, the recipe, the vendor file and the host checks."""
    recipe = form.recipe_obj
    vendor = form.vendor_obj
    host = form.host_obj
    size = vendor.size_bytes if vendor else 0
    checks = builds.host_checks(host, size, recipe) if host and recipe else []
    source = form.chosen_source
    previous = builds.previous_commit(source) if source else ""
    changes = build_sources.changes_since(source, previous) if source else []
    return {
        "previous_commit": previous,
        "changes": changes,
        "changes_summary": changes[-1] if changes and "changed" in changes[-1] else "",
        "links": _git_links(source, recipe, previous),
        "checks_ok": bool(checks) and all(check.state == "ok" for check in checks),
        "advanced_open": _advanced_open(request, form),
        "form": form,
        "recipe": recipe,
        "vendor": vendor,
        "host": host,
        "checks": checks,
        "blocked": any(check.state == "fail" for check in checks),
        "source": form.chosen_source,
        "error": error,
        "max_vendor_gb": settings.IMAGE_BUILD_MAX_VENDOR_GB,
        "disk_factor": settings.IMAGE_BUILD_DISK_FACTOR,
        "unfinished_uploads": uploads.unfinished_uploads(
            request.user, ImageUpload.Purpose.VENDOR_FILE
        ),
    }


class BuildView(RoleRequiredMixin, View):
    """The "Build an image" dialog and the start of a build."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the dialog (htmx) or the build page."""
        form = BuildForm(initial={"source": request.GET.get("source", "")})
        template = "image_build/build_modal.html" if is_htmx(request) else "image_build/build.html"
        return vary_on_htmx(render(request, template, _build_context(request, form)))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Start the build, or show the errors (422)."""
        form = BuildForm(request.POST)
        error = ""
        try:
            build = BuildCrud(request.user).start_form(form)
        except Invalid:
            pass
        except Conflict as refused:
            error = refused.message
        else:
            message = f"Build of {build.target_reference} queued on {build.host.name}"
            return _done(request, message)
        template = "image_build/build_modal.html" if is_htmx(request) else "image_build/build.html"
        context = _build_context(request, form, error)
        return vary_on_htmx(render(request, template, context, status=422))


class BuildCancelView(RoleRequiredMixin, View):
    """Cancel a build that is preparing or building."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Cancel it, then refresh the pane."""
        build = get_object_or_404(ImageBuild, pk=pk)
        try:
            BuildCrud(request.user).cancel(pk)
        except Conflict as error:
            return _done(request, error.message, ok=False)
        return _done(request, f"Build of {build.target_reference} cancelled")


class VendorFileDeleteView(RoleRequiredMixin, View):
    """Delete a vendor file kept in the store; the builds keep its name and SHA-256."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete it, then refresh the pane."""
        try:
            name = BuildCrud(request.user).delete_vendor_file(pk)
        except (Conflict, NotFound) as error:
            return _done(request, error.message, ok=False)
        return _done(request, f"Vendor file {name} deleted")


class BuildFieldsView(RoleRequiredMixin, View):
    """The fields of the build dialog, re-rendered for the values chosen so far."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Render the fields (htmx), or go back to the dialog page."""
        if not is_htmx(request):
            return redirect(reverse("images:build"))
        form = BuildForm(request.POST)
        form.refresh()
        form = BuildForm(initial=form.data.dict())
        context = _build_context(request, form)
        return vary_on_htmx(render(request, "image_build/partials/build_fields.html", context))
