"""Configuration actions: versions, one version's text, upload, extraction.

The rules and the writes are ``ConfigCrud`` (``labs.services.config_crud``), the same
the Configurations tab of the UI uses.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions.common import as_upload
from apps.api.services.actions.lifecycle import queued
from apps.api.services.errors import BadRequest
from apps.labs.services.config_crud import ConfigCrud


def list_configs(caller: Caller, lab_id) -> dict:
    """Return the routers and firewalls of a lab with their saved versions, newest first."""
    lab, nodes = ConfigCrud(caller.user).versions(lab_id)
    rows = [
        {
            "node": node.name,
            "node_id": node.pk,
            "extracts": node.template.config_extraction,
            "startup_choice": node.startup_choice,
            "startup_version": node.startup_version_id,
            "versions": [serialize.config_row(config) for config in versions],
        }
        for node, versions in nodes
    ]
    return {"lab": lab.pk, "nodes": rows}


def get_config(caller: Caller, lab_id, node_ref, version="latest") -> dict:
    """Return one saved version of a node with its text (``latest`` by default)."""
    return serialize.config_row(
        ConfigCrud(caller.user).get(lab_id, node_ref, version), content=True
    )


def diff_configs(caller: Caller, lab_id, node_ref, old=None, new="latest") -> dict:
    """Return the unified diff of two saved versions of a node (read access), as the Compare
    panel: ``new`` defaults to the latest version, ``old`` to the one before it."""
    older, newer, lines = ConfigCrud(caller.user).diff(lab_id, node_ref, old, new)
    return {
        "node": newer.node.name,
        "old": serialize.config_row(older),
        "new": serialize.config_row(newer),
        "diff": "\n".join(lines),
    }


def configs_zip(caller: Caller, lab_id) -> tuple[str, bytes]:
    """Return the name of a lab and the zip of the latest version of each node (read access)."""
    return ConfigCrud(caller.user).zip(lab_id)


def upload_config(caller: Caller, lab_id, node_ref, data: dict, upload=None) -> dict:
    """Save a file (multipart ``file``, or ``content`` text) as the next version of a node,
    with the checks of the upload dialog; the same file as the latest version
    saves nothing (``created`` false)."""
    caller.require_write()
    if upload is None:
        content = data.get("content")
        if not isinstance(content, str) or not content:
            raise BadRequest("Send the configuration as content (text) or a multipart file.")
        upload = as_upload(f"{node_ref}.cfg", content.encode())
    result = ConfigCrud(caller.user).upload(lab_id, node_ref, data, upload)
    return {"created": result.created, "config": serialize.config_row(result.config)}


def extract(caller: Caller, lab_id, data: dict) -> dict:
    """Extract configurations now, without stopping: every node that extracts, or
    ``node`` only; ``comment`` goes on the versions."""
    caller.require_write()
    operation, _ = ConfigCrud(caller.user).extract(lab_id, data)
    return queued(operation)


def _version(caller: Caller, lab_id, node_ref, version):
    """Return the saved version ``version`` (a number or ``latest``) of a node (read access)."""
    return ConfigCrud(caller.user).get(lab_id, node_ref, version)


def pin_config(caller: Caller, lab_id, node_ref, version, data: dict) -> dict:
    """Pin a saved version (the retention never deletes it) or unpin it: ``pinned`` (default
    true)."""
    caller.require_write()
    pinned = data.get("pinned", True)
    if not isinstance(pinned, bool):
        raise BadRequest("pinned must be true or false.")
    config = _version(caller, lab_id, node_ref, version)
    return {"config": serialize.config_row(ConfigCrud(caller.user).pin(lab_id, config.pk, pinned))}


def delete_config(caller: Caller, lab_id, node_ref, version) -> dict:
    """Delete a saved version and its file. A node that booted with it boots with its latest
    saved version (``startup_reset`` true)."""
    caller.require_write()
    config = _version(caller, lab_id, node_ref, version)
    _, was_chosen = ConfigCrud(caller.user).delete(lab_id, config.pk)
    return {"deleted": config.version, "node": config.node.name, "startup_reset": was_chosen}


def ascii_copy(caller: Caller, lab_id, node_ref, version) -> dict:
    """Save the ASCII transliteration of a saved version as the next version of its node (for
    a console that cannot show accented characters)."""
    caller.require_write()
    config = _version(caller, lab_id, node_ref, version)
    result = ConfigCrud(caller.user).ascii_copy(lab_id, config.pk)
    return {"created": result.created, "config": serialize.config_row(result.config)}


def set_startup(caller: Caller, lab_id, node_ref, data: dict) -> dict:
    """Choose what a node boots with at the next start: ``startup`` is ``latest``,
    ``template`` or a version number of the node."""
    caller.require_write()
    value = data.get("startup")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise BadRequest("startup must be latest, template or a version number.")
    value = str(value)
    if value not in ("latest", "template"):
        if not value.isdigit():
            raise BadRequest("startup must be latest, template or a version number.")
        value = str(_version(caller, lab_id, node_ref, int(value)).pk)
    node, version = ConfigCrud(caller.user).set_startup(lab_id, node_ref, value)
    node.refresh_from_db(fields=["startup_choice", "startup_version"])
    return {
        "node": node.name,
        "startup_choice": node.startup_choice,
        "startup_version": version.version if version is not None else None,
    }


def reset_startup(caller: Caller, lab_id) -> dict:
    """Make every node boot with its template default at the next start; saved versions stay."""
    caller.require_write()
    return {"nodes": ConfigCrud(caller.user).reset_startup(lab_id)}
