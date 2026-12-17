"""Image builds (administrators): the build sources and the builds of the Builds tab.

Each action calls one method of the services the Builds tab calls (``BuildSourceCrud``,
``BuildCrud``), so the checks and the refusals are the same. Secrets: the HTTPS token of a
source is write-only (``has_token`` says one is stored); its private SSH key never leaves
NetStudio, the public key is returned to be added on the repository as a deploy key. A build
is followed through its operation (``GET /operations/<id>``, ``wait_operation``), whose log is
the build log.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.errors import BadRequest
from apps.catalog.images.services.build_crud import (
    BUILD_FIELDS,
    SOURCE_FIELDS,
    BuildCrud,
    BuildSourceCrud,
    SavedBuildSource,
)
from apps.catalog.images.services.recipes import Recipe
from apps.catalog.models import BuildSource, ImageBuild, ImageUpload
from apps.core.args import refuse_unknown
from apps.gitsync.services.keys import host_fingerprint
from apps.gitsync.services.urls import strip_userinfo

#: What a source takes through the API: the dialog fields and ``scan``.
SOURCE_API_FIELDS = (*SOURCE_FIELDS, "scan")

# Build sources.


def source_row(source: BuildSource) -> dict:
    """Return a build source as the Builds tab shows it. No secret: the URL loses its user
    info, ``has_token`` says a token is stored; the public SSH key is public."""
    fingerprint, kind = host_fingerprint(source.host_key) if source.host_key else ("", "")
    return {
        "id": source.pk,
        "name": source.name,
        "url": strip_userinfo(source.url),
        "ref": source.ref,
        "auth": source.auth,
        "username": source.username or None,
        "has_token": source.auth == BuildSource.Auth.HTTPS_TOKEN and source.has_secret,
        "ssh_public_key": source.ssh_public_key or None,
        "host_key": {"fingerprint": fingerprint, "type": kind or None} if fingerprint else None,
        "host_key_pending": bool(source.host_key_pending),
        "commit": source.commit or None,
        "recipes": len(source.recipes or []),
        "scanned_at": serialize.when(source.scanned_at),
        "last_error": source.last_error or None,
    }


def _saved_source(saved: SavedBuildSource) -> dict:
    """Return a source just saved with what came after: its key pair for a new SSH source,
    else the scan when one was asked (``scanned``: the recipes found, or ``scan_error``)."""
    return {
        **source_row(saved.source),
        "key_generated": saved.key_generated,
        "scanned": saved.scanned,
        "scan_error": saved.scan_error or None,
    }


def list_sources(caller: Caller) -> dict:
    """Return the build sources by name (administrators)."""
    return {"results": [source_row(s) for s in BuildSourceCrud(caller.user).list()]}


def get_source(caller: Caller, source_id) -> dict:
    """Return one build source (administrators)."""
    return source_row(BuildSourceCrud(caller.user).get(source_id))


def create_source(caller: Caller, data: dict) -> dict:
    """Add a build source, as its dialog (administrators): ``name``, ``url``, ``ref``,
    ``auth``, ``username``, ``token`` (write-only), ``scan``. Left out, the upstream vrnetlab
    of the dialog."""
    caller.require_write()
    refuse_unknown(data, SOURCE_API_FIELDS, "A build source")
    return _saved_source(BuildSourceCrud(caller.user).create(data))


def update_source(caller: Caller, source_id, data: dict) -> dict:
    """Change a build source (administrators): a field left out keeps its value, the token
    too unless the URL changes; ``scan`` scans it again."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(SOURCE_API_FIELDS)}.")
    refuse_unknown(data, SOURCE_API_FIELDS, "A build source")
    return _saved_source(BuildSourceCrud(caller.user).update(source_id, data))


def delete_source(caller: Caller, source_id) -> dict:
    """Delete a build source and its cache (administrators); 409 while a build of it runs."""
    caller.require_write()
    return {"deleted": BuildSourceCrud(caller.user).delete(source_id)}


def scan_source(caller: Caller, source_id) -> dict:
    """Fetch the branch or tag of a source and list its recipes again (administrators)."""
    caller.require_write()
    return source_row(BuildSourceCrud(caller.user).scan(source_id))


def source_refs(caller: Caller, source_id, fresh: bool = False) -> dict:
    """Return the branches and tags of a source (administrators)."""
    branches, tags = BuildSourceCrud(caller.user).refs(source_id, fresh=fresh)
    return {"branches": branches, "tags": tags}


def _recipe_row(recipe: Recipe) -> dict:
    """Return a recipe as the build dialog offers it."""
    return {
        "path": recipe.path,
        "label": recipe.label,
        "known": recipe.known,
        "kind": recipe.kind or None,
        "disk_pattern": recipe.disk_pattern or None,
        "kvm_at_build": recipe.kvm_at_build,
        "example_file": recipe.example_file or None,
        "example_version": recipe.example_version or None,
    }


def source_recipes(caller: Caller, source_id) -> dict:
    """Return the recipes of a scanned source, at its commit (administrators)."""
    choices = BuildCrud(caller.user).recipes(source_id)
    return {
        "source": choices.source.name,
        "commit": choices.source.commit,
        "results": [_recipe_row(recipe) for recipe in choices.recipes],
    }


# Builds.


def vendor_file_row(upload: ImageUpload) -> dict:
    """Return a vendor file ready for a build."""
    return {
        "id": upload.pk,
        "filename": upload.filename,
        "size_bytes": upload.size_bytes,
        "sha256": upload.sha256,
        "created_at": serialize.when(upload.created_at),
    }


def vendor_files(caller: Caller) -> dict:
    """Return the vendor files ready for a build, newest first (administrators)."""
    return {"results": [vendor_file_row(u) for u in BuildCrud(caller.user).vendor_files()]}


def delete_vendor_file(caller: Caller, upload_id) -> dict:
    """Delete a vendor file and its file in the store (administrators); 409 while a running
    build uses it. The builds keep its name, size and SHA-256."""
    caller.require_write()
    return {"deleted": BuildCrud(caller.user).delete_vendor_file(upload_id)}


def build_rows(caller: Caller):
    """Return the builds, newest first, for a paged list (administrators)."""
    return BuildCrud(caller.user).list()


def _named(row) -> dict | None:
    """Return ``{"id", "name"}`` of a related row, None without one."""
    return {"id": row.pk, "name": row.name} if row is not None else None


def build_row(build: ImageBuild) -> dict:
    """Return a build as the Builds tab shows it; its log is the log of its operation."""
    return {
        "id": build.pk,
        "status": build.status,
        "status_message": build.status_message or None,
        "active": build.is_active,
        "source": _named(build.source),
        "source_url": strip_userinfo(build.source_url),
        "commit": build.commit,
        "recipe": build.recipe,
        "kind": build.kind or None,
        "version": build.version,
        "target_reference": build.target_reference,
        "vendor_file": {
            "id": build.vendor_upload_id,
            "filename": build.vendor_filename,
            "sha256": build.vendor_sha256,
            "size_bytes": build.vendor_size_bytes,
        },
        "disk_filename": build.disk_filename,
        "host": _named(build.host),
        "keep_on_host": build.keep_on_host,
        "keep_vendor_file": build.keep_vendor_file,
        "push_registry": _named(build.push_registry),
        "push_reference": build.push_reference or None,
        "pushed_to": build.pushed_to or None,
        "pushed_at": serialize.when(build.pushed_at),
        "update_template": build.update_template,
        "template": _named(build.template),
        "image": {"id": build.image_id, "reference": build.image.reference}
        if build.image_id
        else None,
        "operation": serialize.operation_row(build.operation) if build.operation_id else None,
        "created_by": build.created_by.get_username() if build.created_by_id else None,
        "created_at": serialize.when(build.created_at),
    }


def get_build(caller: Caller, build_id) -> dict:
    """Return one build with its operation (administrators)."""
    return build_row(BuildCrud(caller.user).get(build_id))


def start_build(caller: Caller, data: dict) -> dict:
    """Start a build, as the build dialog (administrators). Returns the build and its
    operation."""
    caller.require_write()
    refuse_unknown(data, BUILD_FIELDS, "A build")
    build = BuildCrud(caller.user).start(data)
    row = get_build(caller, build.pk)
    return {"build": row, "operation": row["operation"]}


def cancel_build(caller: Caller, build_id) -> dict:
    """Cancel a build that is preparing or building (administrators)."""
    caller.require_write()
    return build_row(BuildCrud(caller.user).cancel(build_id))
