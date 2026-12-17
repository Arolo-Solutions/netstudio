"""Image builds, once, for the Builds tab, the REST API and the MCP tools: the build sources
(Git repositories of vrnetlab recipes) and the builds made from them.

``BuildSourceCrud(user)`` and ``BuildCrud(user)`` are for administrators. A source is checked by
``BuildSourceForm`` and a build by ``BuildForm``, the forms of their dialogs, whatever the
caller: the API turns its JSON into the same post, so a value is refused the same way
everywhere, and a value left out of a build takes what the dialog proposes (the file name the
Makefile expects, the reference of the image). Secrets: the HTTPS token of a source is
write-only, its private SSH key never leaves NetStudio; the public key is shown, to add on the
repository as a read-only deploy key.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import QuerySet

from apps.catalog.images.forms.build import BuildForm
from apps.catalog.images.forms.build_source import BuildSourceForm
from apps.catalog.images.services import build as builds
from apps.catalog.images.services import build_sources
from apps.catalog.images.services import upload as uploads
from apps.catalog.images.services.recipes import Recipe, recipe_for
from apps.catalog.models import BuildSource, ImageBuild, ImageUpload
from apps.core import events
from apps.core.args import bool_arg, form_strings
from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound, invalid_form
from apps.gitsync.services.errors import GitError
from apps.labs.services.access import is_administrator

#: The text fields of the source dialog; ``token`` is the write-only HTTPS token.
SOURCE_FIELDS = ("name", "url", "ref", "auth", "username", "token")
#: What a new source starts with when left out, as the dialog shows it: upstream vrnetlab.
NEW_SOURCE_DEFAULTS = {
    "name": build_sources.DEFAULT_NAME,
    "url": build_sources.DEFAULT_URL,
    "ref": build_sources.DEFAULT_REF,
    "auth": BuildSource.Auth.NONE,
}
#: The text fields of the build dialog (ids are given as numbers).
BUILD_TEXT_FIELDS = ("recipe", "version", "disk_filename", "target_reference", "push_reference")
#: The fields of the build dialog that name a row by its id.
BUILD_ID_FIELDS = ("source", "vendor_upload", "host", "push_registry", "template")
#: The options of the build dialog.
BUILD_FLAGS = ("keep_on_host", "keep_vendor_file", "update_template")
BUILD_FIELDS = BUILD_TEXT_FIELDS + BUILD_ID_FIELDS + BUILD_FLAGS


def _admin(user) -> None:
    """Refuse anyone but an administrator (403 ``admin_only``)."""
    if not is_administrator(user):
        raise Forbidden("Only administrators can do this.", code="admin_only")


def _pk(value, what: str) -> int:
    """Return ``value`` as an id (404 for one that is not a number)."""
    try:
        return int(value)
    except TypeError, ValueError:
        raise NotFound(f"No {what} matches the given id.") from None


@dataclass
class SavedBuildSource:
    """A source just added or changed, and what came after, as the dialog does it: a new SSH
    source gets its key pair (``key_generated``: add the public key on the repository, then
    scan); another is scanned only when asked (``scanned``: the recipes found, or
    ``scan_error``)."""

    source: BuildSource
    key_generated: bool = False
    scanned: list[str] | None = None
    scan_error: str = ""


def source_values(source: BuildSource) -> dict[str, str]:
    """Return the values of ``source`` as its dialog posts them (no token: empty keeps it)."""
    return {
        "name": source.name,
        "url": source.url,
        "ref": source.ref,
        "auth": source.auth,
        "username": source.username,
        "token": "",
    }


class BuildSourceCrud:
    """What ``user`` may do on the build sources (administrators)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self) -> QuerySet[BuildSource]:
        """Return the sources by name."""
        _admin(self.user)
        return BuildSource.objects.order_by("name")

    def get(self, source_id) -> BuildSource:
        """Return source ``source_id`` (404 for an unknown id)."""
        _admin(self.user)
        source = BuildSource.objects.filter(pk=_pk(source_id, "build source")).first()
        if source is None:
            raise NotFound("No build source matches the given id.")
        return source

    def form(self, data: Mapping | None = None, source: BuildSource | None = None):
        """Return the source dialog, bound to ``data`` when given (administrators)."""
        _admin(self.user)
        return BuildSourceForm(data, instance=source)

    def _save(self, form: BuildSourceForm) -> SavedBuildSource:
        """Save a valid ``form``, then give a new SSH source its key, or scan it when asked."""
        if not form.is_valid():
            raise invalid_form(form, "The build source was not saved.")
        code = "source.changed" if form.instance.pk else "source.created"
        changes = events.saved_changes(form.instance)
        source = form.save()
        events.record(code, f"Build source {source.name}", changes=changes)
        saved = SavedBuildSource(source)
        if source.is_ssh and not source.has_secret:
            build_sources.generate_ssh_key(source)
            saved.key_generated = True
        elif form.cleaned_data["confirm_scan"]:
            try:
                saved.scanned = build_sources.scan_source(source)
            except GitError as error:
                saved.scan_error = str(error)
        source.refresh_from_db()
        return saved

    @staticmethod
    def _values(data: Mapping) -> dict:
        """Return the dialog values of ``data``: its text fields, and ``scan`` (a boolean in
        JSON, the ``confirm_scan`` box of the page) as the box posts it."""
        values: dict = form_strings(data, SOURCE_FIELDS)
        if "confirm_scan" in data:  # the page posts the box itself
            values["confirm_scan"] = data.get("confirm_scan")
        elif bool_arg(data, "scan"):
            values["confirm_scan"] = "on"
        return values

    def create(self, data: Mapping) -> SavedBuildSource:
        """Add a source, as its dialog (administrators): ``name``, ``url``, ``ref``, ``auth``
        (upstream vrnetlab, public, when left out), ``username`` and ``token`` with an HTTPS
        token, ``scan`` to scan it at once. ``Invalid`` carries the bound form."""
        _admin(self.user)
        return self._save(self.form({**NEW_SOURCE_DEFAULTS, **self._values(data)}))

    def update(self, source_id, data: Mapping) -> SavedBuildSource:
        """Change a source (administrators): a field left out keeps its value, the token too
        unless the URL changes; ``scan`` scans it again. ``Invalid`` carries the bound form."""
        source = self.get(source_id)
        values = {**source_values(source), **self._values(data)}
        return self._save(self.form(values, source))

    def delete(self, source_id) -> str:
        """Delete a source and its cache repository (administrators); its builds keep the URL
        and the commit they used. 409 ``refused`` while one of its builds runs. Returns its
        name."""
        self.get(source_id)
        with transaction.atomic():
            source = BuildSource.objects.select_for_update().filter(pk=_pk(source_id, "")).first()
            if source is None:
                raise NotFound("No build source matches the given id.")
            name = source.name
            if source.builds.filter(status__in=ImageBuild.ACTIVE_STATUSES).exists():
                raise Conflict(f"{name} has a build running: delete it later.", code="refused")
            build_sources.delete_source(source)
        return name

    def scan(self, source_id) -> BuildSource:
        """Fetch the branch or tag of a source and list its recipes again (administrators).
        409 ``git_error`` when the repository cannot be read (the error is kept on the
        source)."""
        source = self.get(source_id)
        try:
            build_sources.scan_source(source)
        except GitError as error:
            raise Conflict(f"{source.name}: {error}", code="git_error") from None
        return source

    def refs(self, source_id, *, fresh: bool = False) -> tuple[list[str], list[str]]:
        """Return the branches and the tags of a source (``git ls-remote``, kept 5 minutes;
        ``fresh`` asks again), as the Branch or tag field lists them (administrators)."""
        source = self.get(source_id)
        try:
            return build_sources.list_refs(source, fresh=fresh)
        except GitError as error:
            raise Conflict(f"{source.name}: {error}", code="git_error") from None


@dataclass
class BuildChoices:
    """What the build dialog offers for a source: its recipes at the scanned commit."""

    source: BuildSource
    recipes: list[Recipe] = field(default_factory=list)


class BuildCrud:
    """What ``user`` may do on the image builds (administrators)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self) -> QuerySet[ImageBuild]:
        """Return the builds, newest first."""
        _admin(self.user)
        return ImageBuild.objects.select_related(
            "source", "host", "operation", "image", "push_registry", "template", "created_by"
        ).order_by("-created_at", "-pk")

    def get(self, build_id) -> ImageBuild:
        """Return build ``build_id`` (404 for an unknown id)."""
        build = self.list().filter(pk=_pk(build_id, "build")).first()
        if build is None:
            raise NotFound("No build matches the given id.")
        return build

    def recipes(self, source_id) -> BuildChoices:
        """Return the recipes of a scanned source, as the dialog offers them (administrators;
        409 ``refused`` for a source not scanned yet)."""
        source = BuildSourceCrud(self.user).get(source_id)
        if not source.commit:
            raise Conflict(f"{source.name} is not scanned yet: scan it first.", code="refused")
        return BuildChoices(source, [recipe_for(path) for path in source.recipes or []])

    def vendor_files(self) -> list[ImageUpload]:
        """Return the vendor files ready for a build, newest first (administrators)."""
        _admin(self.user)
        return builds.vendor_files()

    def delete_vendor_file(self, upload_id) -> str:
        """Delete a vendor file and its file in the store (administrators): the builds that used
        it keep its name, size and SHA-256. 409 ``refused`` while a build running uses it.
        Returns its file name."""
        _admin(self.user)
        files = ImageUpload.objects.filter(purpose=ImageUpload.Purpose.VENDOR_FILE)
        with transaction.atomic():
            upload = files.select_for_update().filter(pk=_pk(upload_id, "vendor file")).first()
            if upload is None:
                raise NotFound("No vendor file matches the given id.")
            name = upload.filename
            running = ImageBuild.objects.filter(
                vendor_upload=upload, status__in=ImageBuild.ACTIVE_STATUSES
            )
            if running.exists():
                raise Conflict(f"A running build uses {name}: delete it later.", code="refused")
            uploads.delete_upload_file(upload)
            events.record("image.file_deleted", f"Vendor file {name}")
        return name

    @staticmethod
    def form_values(data: Mapping) -> dict[str, str]:
        """Return the values of a build as the dialog posts them: text as is, an id as its
        text, an option as ``on`` or empty. Another type is a ``BadRequest``."""
        values = form_strings(data, BUILD_TEXT_FIELDS)
        for key in BUILD_ID_FIELDS:
            value = data.get(key)
            if value is None or value == "":
                continue
            if isinstance(value, bool) or not isinstance(value, int | str):
                raise BadRequest(f"{key} must be an id.")
            values[key] = str(value)
        for key in BUILD_FLAGS:
            values[key] = "on" if bool_arg(data, key) else ""
        return values

    def start(self, data: Mapping) -> ImageBuild:
        """Start a build, as the build dialog (administrators): ``source``, ``recipe`` (a path of
        its recipes), ``vendor_upload`` (a vendor file ready, ``vendor_files``), ``version``,
        ``host`` (the build host); ``disk_filename`` and ``target_reference`` take what the dialog
        proposes when left out; the options ``keep_on_host``, ``keep_vendor_file``,
        ``push_registry`` with ``push_reference``, ``update_template`` with ``template`` (left
        out: the first of the kind, or one created). ``Invalid`` carries the bound form; 409
        ``refused`` with the reason of the dialog (no such recipe, vendor file gone, a check of
        the host failed, a build already running on it)."""
        _admin(self.user)
        values = self.form_values(data)
        if values.get("vendor_upload"):
            values["uploaded_vendor"] = values["vendor_upload"]
        return self.start_form(BuildForm(values))

    def start_form(self, form: BuildForm) -> ImageBuild:
        """Start the build of a bound build ``form`` (the dialog's post, or ``start``'s):
        proposed values are filled in, then the form is checked and the build queued."""
        _admin(self.user)
        form.refresh()
        if not form.is_valid():
            raise invalid_form(form, "The build was not started.")
        data = form.cleaned_data
        try:
            return builds.start_build(
                source=data["source"],
                recipe_path=data["recipe"],
                vendor_upload=data["vendor"],
                version=data["version"],
                disk_filename=data["disk_filename"],
                target_reference=data["target_reference"],
                host=data["host"],
                user=self.user,
                keep_on_host=data["keep_on_host"],
                keep_vendor_file=data["keep_vendor_file"],
                push_registry=data["push_registry"],
                push_reference=data["push_reference"].strip(),
                update_template=data["update_template"],
                template=data.get("template"),
            )
        except builds.BuildRefused as error:
            raise Conflict(str(error), code="refused", form=form) from None
        except ValueError as error:
            form.add_error("disk_filename", str(error))
            raise invalid_form(form, "The build was not started.") from None

    def cancel(self, build_id) -> ImageBuild:
        """Cancel a build that is preparing or building (administrators): its operation ends
        cancelled and the daemon stops the job. 409 ``refused`` once the image is in the
        library."""
        build = self.get(build_id)
        try:
            builds.cancel_build(build, self.user)
        except builds.BuildRefused as error:
            raise Conflict(str(error), code="refused") from None
        return self.get(build.pk)
