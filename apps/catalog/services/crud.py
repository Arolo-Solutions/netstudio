"""Templates, stacks and packs, once, for their pages, the REST API and the MCP tools.

- ``TemplateCrud(user)`` lives in ``template_crud``: every role with an account reads
  the templates of the palette; administrators read, create, change, enable, disable and
  delete them through the form of the template page.
- ``StackCrud``, ``PackCrud``, ``PackSourceCrud``: administrators. A stack is saved from the form
  of its page (``save`` takes the form-shaped post: its members are rows, its default login and
  steps editor are typed there); the API reads, enables, disables and deletes stacks. A pack is
  saved from a plain dict. A Git source of packs is saved through the form of its dialog: its
  HTTPS token is accepted and never returned, its private SSH key never leaves NetStudio.

A refusal is a ``DomainError``: ``Invalid`` carries the bound form, ``Conflict`` ``in_use`` says a
stack, pack or source is used, ``Conflict`` ``git_error`` a repository that cannot be read.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import QuerySet

from apps.catalog.forms import PackFileForm, PackForm, PackSourceForm, StackForm
from apps.catalog.models import Pack, PackFile, PackSource, Stack
from apps.catalog.models.pack import MAX_FILE_SIZE
from apps.catalog.services import pack_git, pack_layout, pack_sources, packs, stacks
from apps.core import events
from apps.core.args import form_strings, list_arg, text_arg
from apps.core.errors import Conflict, Forbidden, Invalid, NotFound, invalid_form
from apps.gitsync.services.errors import GitError
from apps.labs.services.access import is_administrator

#: Longest name of a pack file (the column of ``PackFile.name``).
MAX_NAME = 200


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


class StackCrud:
    """What an administrator may read and do on the stacks."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self, search: str = "", state: str = "") -> list[dict]:
        """Return the stacks with their usage (``stacks.stack_rows``)."""
        _admin(self.user)
        return stacks.stack_rows(search, state)

    def get(self, stack_id) -> tuple[Stack, stacks.StackUsage]:
        """Return a stack and its usage (404 otherwise)."""
        _admin(self.user)
        stack = Stack.objects.filter(pk=_pk(stack_id, "stack")).first()
        if stack is None:
            raise NotFound("No stack matches the given id.")
        return stack, stacks.usage(stack)

    def save(self, form_data: Mapping, stack_id=None) -> Stack:
        """Create a stack, or change one (``stack_id``), from the post of its page: the members are
        rows, the steps a JSON text. ``Invalid`` carries the form."""
        _admin(self.user)
        instance = self.get(stack_id)[0] if stack_id is not None else None
        form = StackForm(form_data, instance=instance)
        if not form.is_valid():
            raise invalid_form(form, "The stack was not saved.")
        stack = stacks.save_stack(form.save(commit=False), self.user)
        stack.form_warnings = list(form.warnings)
        return stack

    def save_definition(self, data: Mapping, stack_id=None) -> Stack:
        """Create a stack, or change one (``stack_id``), from its definition text and its steps
        (``save_stack`` of the API): the same form and checks as the
        page. A change keeps what the body leaves out: the identity fields, the steps, the API
        and the instance settings. ``step_list`` and ``settings`` (the names of the detail) are
        read as ``steps`` and ``instance_settings``."""
        from apps.catalog.forms.stack import post_from_definition

        _admin(self.user)
        if not isinstance(data, Mapping):
            raise Invalid("The body must be an object.")
        if not isinstance(data.get("definition"), str):
            raise Invalid("definition must be the YAML text of the stack.")
        body = dict(data)
        for alias, name in (("step_list", "steps"), ("settings", "instance_settings")):
            if alias in body and name not in body:
                body[name] = body.pop(alias)
        if not isinstance(body.get("steps", []), list):
            raise Invalid("steps must be a list of steps.")
        if not isinstance(body.get("api") or {}, Mapping):
            raise Invalid("api must be an object: {url, auth, insecure_tls}.")
        settings = body.get("instance_settings") or []
        if not isinstance(settings, list) or not all(isinstance(s, Mapping) for s in settings):
            raise Invalid("instance_settings must be a list of {name, default, label}.")
        if stack_id is not None:
            stack = self.get(stack_id)[0]
            for name in ("name", "vendor", "description", "logo", "instance_name"):
                body.setdefault(name, getattr(stack, name))
            body.setdefault("steps", stack.steps or [])
            body.setdefault("api", stack.api or {})
            body.setdefault("instance_settings", stack.instance_settings or [])
        post, errors = post_from_definition(body)
        if post is None:
            first = errors[0] if errors else ""
            raise Invalid(
                f"The stack was not saved. {first}".strip(),
                details={"fields": {"definition": errors}},
            )
        return self.save(post, stack_id)

    def provisioning(self, stack_id, limit: int = 8) -> list[dict]:
        """The last provisioning of each instance of a stack (newest labs first): the run and the
        first step that failed in it."""
        stack, _ = self.get(stack_id)
        return stacks.last_provisioning(stack, limit)

    def set_enabled(self, stack_id, enabled: bool) -> Stack:
        """Show or hide a stack in the studio palette."""
        stack, _ = self.get(stack_id)
        stacks.set_enabled(stack, bool(enabled))
        return stack

    def delete(self, stack_id) -> Stack:
        """Delete a stack no lab has an instance of (409 ``in_use``: disable it instead)."""
        stack, _ = self.get(stack_id)
        try:
            stacks.delete_stack(stack)
        except stacks.StackInUse as error:
            raise Conflict(str(error), code="in_use") from None
        return stack


class PackCrud:
    """What an administrator may read and do on the packs of the catalog."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self, stack_slug: str = "") -> list[dict]:
        """Return the packs with their file and step counts, version and stacks."""
        _admin(self.user)
        stack = Stack.objects.filter(slug=stack_slug).first() if stack_slug else None
        return packs.pack_rows(stack)

    def get(self, pack_id) -> Pack:
        """Return a pack with its source (404 otherwise)."""
        _admin(self.user)
        pack = Pack.objects.select_related("source").filter(pk=_pk(pack_id, "pack")).first()
        if pack is None:
            raise NotFound("No pack matches the given id.")
        return pack

    def save(self, data: Mapping, pack_id=None) -> Pack:
        """Create a pack, or change one that is not read from Git: ``name``, ``description``,
        ``steps`` (a list of step objects, or its JSON text) and ``stacks`` (the ids of the stacks
        it is written for, at least one)."""
        _admin(self.user)
        instance = None
        if pack_id is not None:
            instance = self.get(pack_id)
            if instance.source_id:
                raise Conflict(
                    f"{instance.name} is read from Git: change it in its repository.",
                    code="read_only",
                )
        steps = data.get("steps")
        if steps is not None and not isinstance(steps, str):
            steps = json.dumps(steps)
        posted: dict[str, Any] = {
            "name": text_arg(data, "name"),
            "description": text_arg(data, "description"),
            "steps": steps or "",
            "for_stacks": [str(item) for item in list_arg(data, "stacks") or []],
        }
        form = PackForm(posted, instance=instance)
        if not form.is_valid():
            raise invalid_form(form, "The pack was not saved.")
        try:
            pack = packs.save_pack(form.save(commit=False), self.user)
        except ValidationError as error:
            raise Invalid(" ".join(error.messages), form=form) from None
        packs.set_pack_stacks(pack, form.cleaned_data["for_stacks"])
        return pack

    def layout(self, pack_id) -> tuple[dict, list]:
        """Return how the files and steps of a pack fit together: the files grouped by the
        request that sends them (and those no step sends), and for each stack it is written for
        whether it applies it and the step numbers its steps take there."""
        pack = self.get(pack_id)
        return pack_layout.file_groups(pack), pack_layout.where_it_runs(pack)

    def delete(self, pack_id) -> Pack:
        """Delete a pack kept in NetStudio no lab applies (409 ``in_use``). A pack read from Git
        follows its repository (409 ``read_only``): delete its folder, then read the source."""
        pack = self._own(pack_id)
        try:
            packs.delete_pack(pack)
        except packs.PackInUse as error:
            raise Conflict(str(error), code="in_use") from None
        return pack

    def _own(self, pack_id) -> Pack:
        """Return a pack whose files can change: one that is not read from Git."""
        pack = self.get(pack_id)
        if pack.source_id:
            raise Conflict(
                f"{pack.name} is read from Git: change it in its repository.", code="read_only"
            )
        return pack

    def put_file(self, pack_id, data: Mapping, upload) -> tuple[Pack, str, bool]:
        """Add a file to a pack, or replace the one of the same name: ``upload`` is the file
        (10 MB at most), ``name`` defaults to its name. Returns the pack, the name and whether it
        was created."""
        pack = self._own(pack_id)
        form = PackFileForm({"name": text_arg(data, "name")}, {"file": upload})
        if not form.is_valid():
            raise invalid_form(form, "The file was not saved.")
        upload = form.cleaned_data["file"]
        name = form.cleaned_data["name"].strip() or upload.name
        if len(name) > MAX_NAME:
            raise Invalid(f"A file name is {MAX_NAME} characters at most.", form=form)
        try:
            _, created = packs.put_file(pack, name, upload.read())
        except ValidationError as error:
            raise Invalid(" ".join(error.messages), form=form) from None
        return pack, name, created

    def put_files(self, pack_id, uploads: list) -> dict:
        """Add several files at once, each under its own name (a file of the same name is
        replaced; one that is too big or has a bad name is skipped). Returns ``{"added": [...],
        "replaced": [...], "errors": [...]}``; nothing is raised for a single file."""
        pack = self._own(pack_id)
        outcome: dict[str, list[str]] = {"added": [], "replaced": [], "errors": []}
        for upload in uploads:
            if upload.size > MAX_FILE_SIZE:
                outcome["errors"].append(f"{upload.name}: a pack file is at most 10 MB.")
                continue
            if len(upload.name) > MAX_NAME:
                outcome["errors"].append(
                    f"{upload.name[:40]}...: a file name is {MAX_NAME} characters at most."
                )
                continue
            try:
                _, created = packs.put_file(pack, upload.name, upload.read())
            except ValidationError as error:
                outcome["errors"].append(f"{upload.name}: {' '.join(error.messages)}")
                continue
            outcome["added" if created else "replaced"].append(upload.name)
        return outcome

    def delete_file(self, pack_id, file_id) -> PackFile:
        """Remove a file from a pack."""
        pack = self._own(pack_id)
        file = PackFile.objects.filter(pk=_pk(file_id, "file"), pack=pack).first()
        if file is None:
            raise NotFound("No file matches the given id.")
        packs.delete_file(pack, file)
        return file

    def file(self, pack_id, file_id) -> PackFile:
        """Return a file of a pack, to read or download."""
        pack = self.get(pack_id)
        file = PackFile.objects.filter(pk=_pk(file_id, "file"), pack=pack).first()
        if file is None:
            raise NotFound("No file matches the given id.")
        return file

    def read_version(self, pack_id, ref: str = "") -> Any:
        """Read one more version of a pack that comes from Git (a tag, a branch or a commit)."""
        pack = self.get(pack_id)
        if not pack.source_id:
            raise Conflict(f"{pack.name} has no Git source.", code="refused")
        try:
            version = pack_git.read_version(pack, ref.strip())
            change = ("Version read", "", ref.strip() or version.commit[:10])
            events.record("pack.changed", f"Pack {pack.name}", changes=[change])
            return version
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None

    def move_to_git(self, pack_id, source_id, folder: str) -> Pack:
        """Attach a pack that has no source to a folder of a source: from then on its versions
        come from the repository (its own content stays as the version ``legacy``)."""
        pack = self.get(pack_id)
        if pack.source_id:
            raise Conflict(f"{pack.name} is read from Git already.", code="refused")
        source = PackSource.objects.filter(pk=_pk(source_id, "source")).first()
        if source is None:
            raise NotFound("No source matches the given id.")
        folder = folder.strip().strip("/")
        if Pack.objects.filter(source=source, folder=folder).exists():
            raise Conflict(
                f"The folder {folder or '/'} of {source.name} is a pack.", code="refused"
            )
        pack.source, pack.folder = source, folder
        pack.save(update_fields=["source", "folder", "updated_at"])
        events.record(
            "pack.changed", f"Pack {pack.name}", changes=[("Git source", "", source.name)]
        )
        try:
            pack_git.read_version(pack, "")
        except GitError as error:
            pack.warning = f"{pack.name} moved, but no version could be read: {error}"
        return pack


#: The fields of the source dialog; ``token`` is the write-only HTTPS token.
SOURCE_FIELDS = ("name", "url", "default_ref", "auth", "username", "token")


@dataclass
class SavedSource:
    """A source just added or changed, and what came after, as the dialog does it: a new SSH
    source gets its key pair (``key_generated``: add the public key on the repository, then read
    it); any other is read at once (``refs`` and ``sync``, or ``read_error``)."""

    source: PackSource
    key_generated: bool = False
    refs: dict | None = None
    sync: pack_sources.SyncResult | None = None
    read_error: str = ""


def source_values(source: PackSource) -> dict[str, str]:
    """Return the values of ``source`` as its dialog posts them (no token: empty keeps it)."""
    return {
        "name": source.name,
        "url": source.url,
        "default_ref": source.default_ref,
        "auth": source.auth,
        "username": source.username,
        "token": "",
    }


class PackSourceCrud:
    """What an administrator may do on the Git sources of packs. The HTTPS token is write-only
    and the private SSH key never leaves NetStudio; the public key is shown."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def form(self, data: Mapping | None = None, source: PackSource | None = None) -> PackSourceForm:
        """Return the source dialog, bound to ``data`` when given (administrators)."""
        _admin(self.user)
        return PackSourceForm(data, instance=source)

    def _save(self, form: PackSourceForm) -> SavedSource:
        """Save a valid ``form``, then give a new SSH source its key, or read the source."""
        if not form.is_valid():
            raise invalid_form(form, "The source was not saved.")
        code = "source.changed" if form.instance.pk else "source.created"
        changes = events.saved_changes(form.instance)
        source = form.save()
        events.record(code, f"Pack source {source.name}", changes=changes)
        saved = SavedSource(source)
        if source.is_ssh and not source.has_secret:
            pack_sources.generate_ssh_key(source)
            saved.key_generated = True
            return saved
        try:
            saved.refs, saved.sync = self.read(source.pk)
        except Conflict as error:
            saved.read_error = error.message
        source.refresh_from_db()
        return saved

    def create(self, data: Mapping) -> SavedSource:
        """Add a source, as its dialog (administrators): ``name``, ``url``, ``default_ref``
        (default ``main``), ``auth`` (``https_token`` by default, ``ssh_key``, ``none``),
        ``username`` and ``token`` with an HTTPS token. ``Invalid`` carries the bound form."""
        _admin(self.user)
        defaults = {"default_ref": "main", "auth": PackSource.Auth.HTTPS_TOKEN}
        return self._save(self.form({**defaults, **form_strings(data, SOURCE_FIELDS)}))

    def update(self, source_id, data: Mapping) -> SavedSource:
        """Change a source (administrators): a field left out keeps its value; the token left
        out is kept unless the URL changes. Read again once saved. ``Invalid`` carries the bound
        form."""
        source = self.get(source_id)
        values = {**source_values(source), **form_strings(data, SOURCE_FIELDS)}
        return self._save(self.form(values, source))

    def list(self) -> QuerySet[PackSource]:
        """Return the sources by name."""
        _admin(self.user)
        return PackSource.objects.order_by("name")

    def get(self, source_id) -> PackSource:
        """Return a source (404 otherwise)."""
        _admin(self.user)
        source = PackSource.objects.filter(pk=_pk(source_id, "source")).first()
        if source is None:
            raise NotFound("No source matches the given id.")
        return source

    def refresh(self, source_id) -> dict:
        """Read the source (``read``) and return its branches and tags."""
        return self.read(source_id)[0]

    def read(self, source_id) -> tuple[dict, pack_sources.SyncResult]:
        """Ask the repository for its branches and tags (this also shows whether it can be
        read), then make its packs follow the default branch: a new folder is added, a folder
        gone removes its pack unless a lab applies it (``pack_sources.sync_packs``)."""
        source = self.get(source_id)
        try:
            refs = pack_git.list_refs(source)
            return refs, pack_sources.sync_packs(source)
        except GitError as error:
            raise Conflict(f"{source.name}: {error}", code="git_error") from None

    def folders(self, source_id, ref: str = "") -> list[str]:
        """Return the folders that hold a ``pack.json`` and are not a pack of the source yet."""
        source = self.get(source_id)
        try:
            return pack_sources.folders_to_add(source, pack_git.discover(source, ref))
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None

    def folder_rows(self, source_id) -> list[pack_sources.FolderRow]:
        """Return every folder with a ``pack.json`` on the default branch, each with the pack
        added from it, plus the added packs whose folder is gone."""
        source = self.get(source_id)
        try:
            found = pack_git.discover(source)
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None
        return pack_sources.folder_rows(found, list(source.packs.order_by("folder")))

    def preview(self, source_id, folder: str, ref: str = "") -> pack_git.ParsedPack:
        """Read the pack in ``folder`` at ``ref`` without adding it (nothing is saved)."""
        source = self.get(source_id)
        try:
            return pack_git.read_folder(source, folder, ref)[1]
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None

    def add_pack(self, source_id, folder: str, ref: str = "") -> Pack:
        """Add a folder of the source as a pack: read at the chosen version, then created."""
        source = self.get(source_id)
        try:
            return pack_git.add_pack(source, folder, ref)
        except GitError as error:
            raise Conflict(str(error), code="git_error") from None

    def delete(self, source_id) -> PackSource:
        """Delete a source no pack is read from, with its cache (409 ``in_use``)."""
        source = self.get(source_id)
        try:
            pack_sources.delete_source(source)
            events.record("source.deleted", f"Pack source {source.name}")
        except pack_sources.SourceInUse as error:
            raise Conflict(str(error), code="in_use") from None
        return source
