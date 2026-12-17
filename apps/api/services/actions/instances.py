"""Stack instance actions (provisioning) and the packs of a lab: what the
instance panel and the Packs tab do, through ``InstanceCrud`` (``labs.services.instance_crud``).

Reading needs read access on the lab, changing write access. No secret is returned: the account
password and the token a provisioning keeps stay in the UI.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions.lifecycle import queued
from apps.api.services.errors import BadRequest
from apps.labs.services.instance_crud import InstanceCrud

#: The actions of ``lab_pack_action`` (``refs`` and ``apply`` have their own: their answer differs).
PACK_ACTIONS = ("add", "remove", "up", "down", "include", "exclude", "pin", "update")


def list_instances(caller: Caller, lab_id) -> dict:
    """Return the stack instances of a lab with their provisioning state."""
    _, rows = InstanceCrud(caller.user).list(lab_id)
    return {"results": [serialize.instance_row(item, panel) for item, panel in rows]}


def get_instance(caller: Caller, lab_id, ref) -> dict:
    """Return one stack instance (name or id) with its provisioning state."""
    instance, panel = InstanceCrud(caller.user).get(lab_id, ref)
    return serialize.instance_row(instance, panel)


def _row(caller: Caller, lab_id, ref) -> dict:
    """Return the instance after a change."""
    return get_instance(caller, lab_id, ref)


def provision(caller: Caller, lab_id, ref) -> dict:
    """Provision a tool now (the Provision button): the steps of its stack run on its members.
    Returns the operation."""
    caller.require_write()
    return queued(InstanceCrud(caller.user).provision(lab_id, ref))


def forget(caller: Caller, lab_id, ref) -> dict:
    """Forget the values the steps of a tool kept (a token, an id) without a reset: the next
    provisioning fetches them again. Returns their names."""
    caller.require_write()
    return {"forgotten": InstanceCrud(caller.user).forget(lab_id, ref)}


def reset(caller: Caller, lab_id, ref) -> dict:
    """Back to the start state of a tool: its members recreated, volumes empty, kept values
    forgotten, then provisioned again. A stopped lab queues nothing (``operation`` null): its next
    start does it."""
    caller.require_write()
    operation = InstanceCrud(caller.user).reset(lab_id, ref)
    return queued(operation) if operation is not None else {"operation": None, "deferred": True}


def set_settings(caller: Caller, lab_id, ref, data: dict) -> dict:
    """Keep the values given to the settings the stack declares (``values``: name to value);
    they apply at the next provisioning. An empty value goes back to the default."""
    caller.require_write()
    InstanceCrud(caller.user).set_settings(lab_id, ref, data)
    return _row(caller, lab_id, ref)


def lab_packs(caller: Caller, lab_id) -> dict:
    """Return the packs of a lab, in the order they run: the version of each and the
    instances it reaches (each receives the section of its stack)."""
    _, rows = InstanceCrud(caller.user).lab_packs(lab_id)
    return {"results": [serialize.lab_pack_row(row) for row in rows]}


def set_lab_packs(caller: Caller, lab_id, data: dict) -> dict:
    """Make the lab apply the packs ``packs`` (pack ids, in the order they run); a pack
    kept keeps its version."""
    caller.require_write()
    if "packs" not in data:
        raise BadRequest("Send packs: a list of pack ids.")
    InstanceCrud(caller.user).set_packs(lab_id, data["packs"])
    return lab_packs(caller, lab_id)


def apply_lab_packs(caller: Caller, lab_id) -> dict:
    """Apply the packs: provision each instance a pack of the running lab reaches, one
    after the other. Returns the first operation; the others follow it."""
    caller.require_write()
    return queued(InstanceCrud(caller.user).apply_packs(lab_id))


def lab_pack_action(caller: Caller, lab_id, pack_id, action: str, data: dict) -> dict:
    """Add a pack to the lab, remove it, move it up or down, pin it at a version (``ref``: a
    branch, a tag or a commit; empty: the default branch of its repository) or read the branch
    it follows again."""
    caller.require_write()
    if action not in PACK_ACTIONS:
        raise BadRequest(f"action must be one of {', '.join(PACK_ACTIONS)}.")
    done = InstanceCrud(caller.user).pack_action(
        lab_id, action, pack_id, instance=data.get("instance"), ref=str(data.get("ref") or "")
    )
    if action in ("pin", "update"):
        return {**lab_packs(caller, lab_id), "applies": done.applies}
    return lab_packs(caller, lab_id)


def pack_refs(caller: Caller, lab_id, pack_id) -> dict:
    """Ask the repository of a pack for its branches and tags again."""
    caller.require_write()
    return InstanceCrud(caller.user).pack_refs(lab_id, pack_id)
