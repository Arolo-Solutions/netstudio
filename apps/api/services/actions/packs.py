"""Stacks, packs and pack sources (administrators), through ``StackCrud``,
``PackCrud`` and ``PackSourceCrud`` (``catalog.services.crud``).

A stack is read, enabled, disabled and deleted here; its members, default login and steps editor
stay in its page. A pack is created and changed from plain JSON (name, description, steps,
stacks) and its files are uploaded as text or multipart. A Git source is added and changed
through the form of its dialog: its HTTPS token is accepted and never returned (``has_token``),
its private SSH key never leaves NetStudio (the public key is returned).
"""

import base64

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions.common import as_upload
from apps.api.services.errors import BadRequest
from apps.catalog.services.crud import (
    SOURCE_FIELDS,
    PackCrud,
    PackSourceCrud,
    SavedSource,
    StackCrud,
)
from apps.core.args import refuse_unknown


def _enabled(caller: Caller, stack_id, enabled: bool) -> dict:
    """Show or hide a stack in the studio palette (write token, administrators)."""
    caller.require_write()
    stack = StackCrud(caller.user).set_enabled(stack_id, enabled)
    return {"id": stack.pk, "enabled": stack.enabled}


def list_stacks(caller: Caller, search: str = "", state: str = "") -> dict:
    """Return the stacks with where they are used."""
    return {
        "results": [serialize.stack_row(row) for row in StackCrud(caller.user).list(search, state)]
    }


def get_stack(caller: Caller, stack_id) -> dict:
    """Return one stack, with its definition text and its steps in full (what
    ``save_stack`` takes back)."""
    crud = StackCrud(caller.user)
    stack, usage = crud.get(stack_id)
    return {
        **serialize.stack_row({"stack": stack, "usage": usage}),
        "definition": stack.definition,
        "step_list": stack.steps or [],
        "api": {
            "url": (stack.api or {}).get("url", ""),
            "auth": (stack.api or {}).get("auth", ""),
            "insecure_tls": bool((stack.api or {}).get("insecure_tls")),
        },
        "provisioning": serialize.stack_provisioning(crud.provisioning(stack_id)),
    }


def save_stack(caller: Caller, data: dict, stack_id=None) -> dict:
    """Create a stack, or change one (``stack_id``): ``definition`` (the YAML text), ``steps``,
    ``instance_settings``, ``api`` and the identity fields (name, vendor, description, logo,
    instance_name), through the checks of the stack page. Returns the stack and its warnings."""
    caller.require_write()
    stack = StackCrud(caller.user).save_definition(data, stack_id)
    return {**get_stack(caller, stack.pk), "warnings": list(getattr(stack, "form_warnings", []))}


def set_stack_enabled(caller: Caller, stack_id, data: dict) -> dict:
    """Enable or disable a stack: ``enabled`` true or false."""
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        raise BadRequest("enabled must be true or false.")
    return _enabled(caller, stack_id, enabled)


def delete_stack(caller: Caller, stack_id) -> dict:
    """Delete a stack no lab has an instance of (409 ``in_use``: disable it instead)."""
    caller.require_write()
    stack = StackCrud(caller.user).delete(stack_id)
    return {"deleted": stack.name}


def list_packs(caller: Caller, stack: str = "") -> dict:
    """Return the packs with their stacks; ``stack`` narrows them to one stack (slug)."""
    rows = PackCrud(caller.user).list(stack)
    return {"results": [serialize.pack_row(row["pack"]) | _summary(row) for row in rows]}


def _summary(row: dict) -> dict:
    """The counts and version of a pack row."""
    version = row["version"]
    return {
        "files": row["file_count"],
        "step_count": row["step_count"],
        "version": version.short if version is not None else None,
        "used_by": row["usage"].stacks,
        "used_by_labs": row["usage"].labs,
    }


def get_pack(caller: Caller, pack_id) -> dict:
    """Return one pack with its steps, its files grouped by the request that sends them, and
    where it runs in each stack."""
    crud = PackCrud(caller.user)
    groups, runs_on = crud.layout(pack_id)
    return {
        **serialize.pack_row(crud.get(pack_id), files=True),
        "layout": serialize.pack_layout_rows(groups, runs_on),
    }


def save_pack(caller: Caller, data: dict, pack_id=None) -> dict:
    """Create a pack, or change one that is not read from Git: ``name``, ``description``,
    ``steps`` (a list of step objects) and ``stacks`` (stack ids, at least one)."""
    caller.require_write()
    crud = PackCrud(caller.user)
    pack = crud.save(data, pack_id)
    return serialize.pack_row(crud.get(pack.pk), files=True)


def delete_pack(caller: Caller, pack_id) -> dict:
    """Delete a pack no stack or lab applies (409 ``in_use``)."""
    caller.require_write()
    pack = PackCrud(caller.user).delete(pack_id)
    return {"deleted": pack.name}


def put_pack_file(caller: Caller, pack_id, data: dict, upload=None) -> dict:
    """Add a file to a pack, or replace the one of the same name: a multipart ``file``, or JSON
    ``content`` (text) with ``name``. 10 MB at most."""
    caller.require_write()
    if upload is None:
        content = data.get("content")
        encoded = data.get("content_base64")
        if isinstance(content, str) and content:
            upload = as_upload(str(data.get("name") or "file"), content.encode())
        elif isinstance(encoded, str) and encoded:
            try:
                upload = as_upload(str(data.get("name") or "file"), base64.b64decode(encoded))
            except ValueError:
                raise BadRequest("content_base64 is not base64.") from None
        else:
            raise BadRequest("Send content (text), content_base64 or a multipart file.")
    pack, name, created = PackCrud(caller.user).put_file(pack_id, data, upload)
    return {"name": name, "created": created, "pack": serialize.pack_row(pack, files=True)}


def put_pack_files(caller: Caller, pack_id, uploads: list) -> dict:
    """Add several files at once (multipart ``file`` repeated), each under its own name; a file
    of the same name is replaced and one that is refused is reported in ``errors``."""
    caller.require_write()
    return PackCrud(caller.user).put_files(pack_id, uploads)


def delete_pack_file(caller: Caller, pack_id, file_id) -> dict:
    """Remove a file from a pack."""
    caller.require_write()
    file = PackCrud(caller.user).delete_file(pack_id, file_id)
    return {"deleted": file.name}


def get_pack_file(caller: Caller, pack_id, file_id) -> tuple[str, bytes]:
    """Return the name and bytes of a file of a pack."""
    file = PackCrud(caller.user).file(pack_id, file_id)
    return file.name.rsplit("/", 1)[-1], bytes(file.content)


def read_pack_version(caller: Caller, pack_id, data: dict) -> dict:
    """Read one more version of a pack that comes from Git: ``ref`` (a tag, a branch or a
    commit; empty: the default branch)."""
    caller.require_write()
    version = PackCrud(caller.user).read_version(pack_id, str(data.get("ref") or ""))
    return {"commit": version.commit, "short": version.short, "refs": version.refs}


def move_pack_to_git(caller: Caller, pack_id, data: dict) -> dict:
    """Attach a pack that has no source to a ``folder`` of a Git ``source`` (an id)."""
    caller.require_write()
    pack = PackCrud(caller.user).move_to_git(
        pack_id, data.get("source"), str(data.get("folder") or "")
    )
    return {
        **serialize.pack_row(PackCrud(caller.user).get(pack.pk), files=True),
        "warning": getattr(pack, "warning", "") or None,
    }


def list_sources(caller: Caller) -> dict:
    """Return the Git sources of packs (no credential)."""
    return {
        "results": [serialize.source_row(source) for source in PackSourceCrud(caller.user).list()]
    }


def get_source(caller: Caller, source_id) -> dict:
    """Return one Git source of packs (no credential)."""
    return serialize.source_row(PackSourceCrud(caller.user).get(source_id))


def _saved_source(saved: SavedSource) -> dict:
    """Return a source just saved with what came after: its key pair for a new SSH source
    (``ssh_public_key``, to add on the repository before reading it), else the read."""
    data = serialize.source_row(saved.source)
    data["key_generated"] = saved.key_generated
    data["read"] = None
    if saved.refs is not None and saved.sync is not None:
        data["read"] = {
            "tags": sorted(saved.refs["tags"]),
            "branches": sorted(saved.refs["branches"]),
            "added": saved.sync.added,
            "removed": saved.sync.removed,
            "kept": saved.sync.kept,
            "errors": saved.sync.errors,
        }
    data["read_error"] = saved.read_error or None
    return data


def create_source(caller: Caller, data: dict) -> dict:
    """Add a Git source of packs, as its dialog: ``name``, ``url``, ``default_ref``, ``auth``,
    ``username``, ``token`` (write-only). A new SSH source gets its key pair; another is read
    at once (its packs follow the default branch)."""
    caller.require_write()
    refuse_unknown(data, SOURCE_FIELDS, "A source")
    return _saved_source(PackSourceCrud(caller.user).create(data))


def update_source(caller: Caller, source_id, data: dict) -> dict:
    """Change a Git source of packs: a field left out keeps its value; the token is kept unless
    the URL changes. Read again once saved."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(SOURCE_FIELDS)}.")
    refuse_unknown(data, SOURCE_FIELDS, "A source")
    return _saved_source(PackSourceCrud(caller.user).update(source_id, data))


def refresh_source(caller: Caller, source_id) -> dict:
    """Ask the repository of a source for its branches and tags."""
    caller.require_write()
    refs = PackSourceCrud(caller.user).refresh(source_id)
    return {"tags": sorted(refs["tags"]), "branches": sorted(refs["branches"])}


def source_folders(caller: Caller, source_id, ref: str = "") -> dict:
    """List the folders of a source that hold a ``pack.json`` and are not a pack yet."""
    caller.require_write()
    return {"folders": PackSourceCrud(caller.user).folders(source_id, ref)}


def add_source_pack(caller: Caller, source_id, data: dict) -> dict:
    """Add a folder of a source as a pack, read at ``ref``."""
    caller.require_write()
    pack = PackSourceCrud(caller.user).add_pack(
        source_id, str(data.get("folder") or ""), str(data.get("ref") or "")
    )
    return serialize.pack_row(pack, files=True)


def delete_source(caller: Caller, source_id) -> dict:
    """Delete a source no pack is read from (409 ``in_use``)."""
    caller.require_write()
    source = PackSourceCrud(caller.user).delete(source_id)
    return {"deleted": source.name}
