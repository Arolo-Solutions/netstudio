"""Topology actions: read, save, validate, and the granular edits, for REST and MCP.

``save`` is ``PUT /labs/<id>/topology`` and the MCP tool ``save_topology``: the studio payload
with ``expected_version``. The edits (add or remove a node, a link or a stack instance, change a
node) are ``labs.services.topology_edits.TopologyEdits``: they load the stored payload, change it
and save it at the version it was read at (or the ``expected_version`` the caller passed), so a
caller and a user in the studio never overwrite each other silently.
"""

from collections.abc import Callable

from apps.api.services.access import Caller
from apps.api.services.errors import Invalid
from apps.labs.services.topology_crud import TopologyCrud
from apps.labs.services.topology_edits import TopologyEdits


def get(caller: Caller, lab_id) -> dict:
    """Return the stored topology in the studio payload format (read access)."""
    return TopologyCrud(caller.user).get(lab_id)


#: Codes of the issues an image pull fixes, and the hint the API adds to them.
IMAGE_CODES = ("image_missing", "image_not_sendable", "image_none")
PULL_HINT = (
    " An administrator pulls an image with the MCP tool pull_image (or POST"
    " /api/v1/images/pull); list_images shows its state."
)


def with_pull_hint(result: dict) -> dict:
    """Add ``PULL_HINT`` to the image issues of a validation answer (``errors``, ``warnings``)."""
    for key in ("errors", "warnings"):
        for issue in result.get(key) or []:
            if issue.get("code") in IMAGE_CODES and PULL_HINT not in issue["message"]:
                issue["message"] += PULL_HINT
    return result


def _hinted(call: Callable[[], dict]) -> dict:
    """Run a save or a validation: the image issues of its answer, or of its refusal, say how
    an administrator fixes them through the API (``PULL_HINT``)."""
    try:
        return with_pull_hint(call())
    except Invalid as error:
        if isinstance(error.details, dict):
            with_pull_hint(error.details)
        raise


def save(caller: Caller, lab_id, data: dict) -> dict:
    """Save a studio payload (write access): 409 ``conflict`` when someone saved since
    ``expected_version``, 409 ``read_only`` on a deployed lab, 422 on a blocking error."""
    caller.require_write()
    return _hinted(lambda: TopologyCrud(caller.user).save(lab_id, data))


def check(caller: Caller, lab_id, data: dict | None = None) -> dict:
    """Validate the stored topology (read access) or a payload (write access, as the studio
    asks it), writing nothing: ``{ok, errors, warnings}``."""
    return _hinted(lambda: TopologyCrud(caller.user).validate(lab_id, data))


# The granular edits (``TopologyEdits``): the same call for a REST endpoint and an MCP tool.


def _edit(caller: Caller, name: str, lab_id, args: dict) -> dict:
    """Run the edit ``name`` of ``TopologyEdits`` (write token, write access on the lab)."""
    caller.require_write()
    return _hinted(lambda: getattr(TopologyEdits(caller.user), name)(lab_id, args))


def add_node(caller: Caller, lab_id, args: dict) -> dict:
    """Add a node of a template with its defaults (``TopologyEdits.add_node``)."""
    return _edit(caller, "add_node", lab_id, args)


def remove_node(caller: Caller, lab_id, args: dict) -> dict:
    """Remove a node with its links, forwards and volumes."""
    return _edit(caller, "remove_node", lab_id, args)


def set_node(caller: Caller, lab_id, args: dict) -> dict:
    """Change fields of a node; the save validates them."""
    return _edit(caller, "set_node", lab_id, args)


def add_link(caller: Caller, lab_id, args: dict) -> dict:
    """Link two nodes, on their first free interfaces by default."""
    return _edit(caller, "add_link", lab_id, args)


def remove_link(caller: Caller, lab_id, args: dict) -> dict:
    """Remove a link, given by its id or by its two nodes (and interfaces)."""
    return _edit(caller, "remove_link", lab_id, args)


def add_instance(caller: Caller, lab_id, args: dict) -> dict:
    """Drop an instance of an enabled stack, its members built as the studio builds them."""
    return _edit(caller, "add_instance", lab_id, args)


def remove_instance(caller: Caller, lab_id, args: dict) -> dict:
    """Remove a stack instance with its members, their links, forwards and volumes."""
    return _edit(caller, "remove_instance", lab_id, args)
