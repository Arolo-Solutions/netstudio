"""Lifecycle actions: start, stop, pause, resume, apply now, state, operations.

Long actions answer at once with their operation; the client follows it with
``GET /operations/<id>`` or the MCP ``wait_operation``.
"""

import time

from apps.api.services import serialize
from apps.api.services.access import Caller, lab_for
from apps.api.services.actions.topology import PULL_HINT
from apps.api.services.errors import BadRequest, Conflict, NotFound
from apps.api.services.waits import wait_slot
from apps.labs.services.access import Access, effective_access, has_access
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.operations.models import Operation
from apps.operations.services.activity import activity, activity_filters, lab_operations

#: Longest wait of ``wait_operation``, in seconds, and how often it reads the row.
MAX_WAIT_SECONDS, POLL_SECONDS = 20, 1.0
#: Why a wait answered at once although the operation still runs.
BUSY_WAITS = (
    "Too many waits at once (yours or the server's): the operation is shown as it is now;"
    " call again in a few seconds."
)


def queued(operation: Operation) -> dict:
    """Return the answer of an action that queued ``operation``."""
    return {"operation": serialize.operation_row(operation)}


def start(caller: Caller, lab_id, data: dict) -> dict:
    """Start a lab. ``update_images``: the references whose new version to pull
    first; missing or null follows the lab setting "Update images at start"."""
    caller.require_write()
    try:
        return queued(LabLifecycle(caller.user).start(lab_id, data))
    except Conflict as error:
        if "image" in error.message.lower():
            error.message += PULL_HINT
        raise


def stop(caller: Caller, lab_id, data: dict) -> dict:
    """Stop a lab: ``mode`` ``destroy`` (default) or ``pause``, ``extract_configs``
    to save the configurations first. A paused lab is destroyed without extraction."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).stop(lab_id, data))


def pause(caller: Caller, lab_id, data: dict) -> dict:
    """Pause a running lab."""
    return stop(caller, lab_id, {**data, "mode": "pause"})


def resume(caller: Caller, lab_id) -> dict:
    """Resume a paused lab."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).resume(lab_id))


def force_stop(caller: Caller, lab_id) -> dict:
    """Force stop a lab: it is marked stopped at once and the host is cleaned when it
    can be. The operation in progress, if any, is cancelled."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).force_stop(lab_id))


def refresh(caller: Caller, lab_id) -> dict:
    """Ask the daemon of the host for its inventory now: the state of the lab and of
    its nodes is read again."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).refresh(lab_id))


NODE_ACTIONS = ("restart", "stop", "start")


def node_action(caller: Caller, lab_id, node, action: str, data: dict) -> dict:
    """Restart, stop or start one node. ``restart_peers`` (restart): names or ids of
    the linked nodes that restart with it; ``extract_configs`` (stop) saves its configuration
    first."""
    caller.require_write()
    lifecycle = LabLifecycle(caller.user)
    match action:
        case "restart":
            operation = lifecycle.restart_node(lab_id, node, data)
        case "stop":
            operation = lifecycle.stop_node(lab_id, node, data)
        case "start":
            operation = lifecycle.start_node(lab_id, node)
        case _:
            raise BadRequest(f"action must be one of {', '.join(NODE_ACTIONS)}.")
    return queued(operation)


def nodes_action(caller: Caller, lab_id, data: dict) -> dict:
    """Start, stop, restart, extract or run a command on several nodes at once, as the bar of
    the Nodes tab (``LabLifecycle.nodes_action``): ``action``, ``nodes`` (names or ids) and the
    options of the action. Returns the one operation."""
    caller.require_write()
    action = data.get("action")
    if not isinstance(action, str):
        raise BadRequest("action must be one of start, stop, restart, extract, run.")
    return queued(LabLifecycle(caller.user).nodes_action(lab_id, action, data))


def exec_nodes(caller: Caller, lab_id, data: dict) -> dict:
    """Run commands on nodes of a running lab (``LabLifecycle.exec_nodes``). Returns the
    operation; its outputs come with it once it ended (``get_operation``, ``wait_operation``)."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).exec_nodes(lab_id, data))


def apply(caller: Caller, lab_id, data: dict) -> dict:
    """Apply the pending port forward changes now: the lab is redeployed;
    ``extract_configs`` (default true) saves the configurations first."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).apply(lab_id, data))


def continue_without_configs(caller: Caller, lab_id) -> dict:
    """Answer an Apply now, a stop or a pause waiting after a failed extraction (its status is
    ``waiting_user``): go on without the configurations that could not be saved."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).continue_without_configs(lab_id))


def cancel_after_extraction(caller: Caller, lab_id) -> dict:
    """Answer an Apply now, a stop or a pause waiting after a failed extraction: cancel it,
    nothing is stopped and the lab keeps running."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).cancel_after_extraction(lab_id))


def state(caller: Caller, lab_id) -> dict:
    """Return the live state of a lab (read access): nodes, runtime states, addresses."""
    return serialize.lab_live_state(lab_for(caller, lab_id))


def operation_for(caller: Caller, operation_id) -> Operation:
    """Return operation ``operation_id`` when ``caller`` may read it (404 otherwise).

    An operation of a lab needs read access on the lab; one of a host or an image only
    (no lab) is for administrators, as the Activity page.
    """
    try:
        pk = int(operation_id)
    except TypeError, ValueError:
        raise NotFound("No operation matches the given id.") from None
    operation = Operation.objects.select_related("lab", "user").filter(pk=pk).first()
    if operation is None:
        raise NotFound("No operation matches the given id.")
    if operation.lab is not None:
        allowed = effective_access(caller.user, operation.lab) is not None
    else:
        allowed = caller.is_admin
    if not allowed:
        raise NotFound("No operation matches the given id.")
    return operation


def get_operation(caller: Caller, operation_id, *, log_tail: int = 200) -> dict:
    """Return an operation with its steps and its last log lines."""
    operation = operation_for(caller, operation_id)
    return _with_outputs(
        caller, operation, serialize.operation_row(operation, log=True, log_tail=log_tail)
    )


def _with_outputs(caller: Caller, operation: Operation, data: dict) -> dict:
    """Add the outputs of a finished Run command for the user who ran it, with a write token
    and write access on the lab, as the Nodes tab shows them (a configuration may hold keys the
    mask does not know)."""
    if (
        operation.kind == Operation.Kind.NODE_EXEC
        and not operation.is_active
        and operation.user_id == caller.user.pk
        and caller.token.can_write
        and operation.lab is not None
        and has_access(caller.user, operation.lab, Access.WRITE)
    ):
        data["outputs"] = serialize.exec_outputs(operation)
    return data


def wait_operation(caller: Caller, operation_id, timeout=MAX_WAIT_SECONDS) -> dict:
    """Wait until an operation ends, ``timeout`` seconds at most (``MAX_WAIT_SECONDS``).

    Returns the operation as ``get_operation``, with ``timed_out`` when it still runs: call
    again to keep waiting. A wait holds a server thread, so the waits at once are capped per
    user and for the server (``services.waits``): over a cap the call answers at once, with
    ``waited`` false and the reason in ``wait_refused``.
    """
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        raise BadRequest("timeout must be a number of seconds.")
    timeout = max(0.0, min(float(timeout), MAX_WAIT_SECONDS))
    operation = operation_for(caller, operation_id)
    refused = ""
    if operation.is_active and timeout > 0:
        with wait_slot(caller.user.pk) as allowed:
            if allowed:
                deadline = time.monotonic() + timeout
                while operation.is_active and time.monotonic() < deadline:
                    time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
                    operation.refresh_from_db()
            else:
                refused = BUSY_WAITS
    data = _with_outputs(
        caller, operation, serialize.operation_row(operation, log=True, log_tail=50)
    )
    data["timed_out"] = operation.is_active
    data["waited"] = not refused
    if refused:
        data["wait_refused"] = refused
    return data


def activity_rows(caller: Caller, query):
    """Return the operations of every lab, host and image, newest first, narrowed like the
    Activity page (administrators): ``q``, ``target``, ``kind``, ``result``, ``user`` and
    ``period`` (7 days by default)."""
    caller.require_admin()
    return activity(activity_filters(query))


def clear_volume(caller: Caller, lab_id, volume_id) -> dict:
    """Delete the data of one volume of an app of a stopped or draft lab (write access): it
    starts empty at the next start."""
    caller.require_write()
    return queued(LabLifecycle(caller.user).clear_volume(lab_id, volume_id))


def lab_operation_rows(caller: Caller, lab_id):
    """Return the operations of a lab, newest first (read access), for a page."""
    return lab_operations(lab_for(caller, lab_id))
