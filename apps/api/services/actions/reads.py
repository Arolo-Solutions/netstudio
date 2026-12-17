"""Read actions: the log of a container, the folders and files of a volume, through
``ReadCrud`` (``labs.services.read_crud``).

A read asks the daemon: the call answers at once with the request (an operation that holds
nothing), and ``result`` says where it stands. Write access on the lab is needed.
"""

import time

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions.lifecycle import MAX_WAIT_SECONDS, POLL_SECONDS
from apps.api.services.errors import BadRequest
from apps.api.services.waits import wait_slot
from apps.labs.services.read_crud import ReadCrud


def _int(value, name: str) -> int:
    """Return ``value`` as an integer, or a 400."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadRequest(f"{name} must be an integer.")
    return value


def logs(caller: Caller, lab_id, node, data: dict) -> dict:
    """Ask for the last ``lines`` (50, 200, 1000...) of the log of a node's container. Returns the
    request: follow it with ``result``."""
    caller.require_write()
    operation = ReadCrud(caller.user).logs(lab_id, node, _int(data.get("lines", 200), "lines"))
    return {"operation": operation.pk, "kind": "logs"}


def volume(caller: Caller, lab_id, volume_id, data: dict, *, file: bool = False) -> dict:
    """Ask for a folder of a volume (``path``, default ``/``), or for a file (``file``, 1 MB at
    most). Returns the request: follow it with ``result``."""
    caller.require_write()
    path = data.get("path", "/")
    if not isinstance(path, str):
        raise BadRequest("path must be a string.")
    operation = ReadCrud(caller.user).volume(lab_id, volume_id, path, file=file)
    return {"operation": operation.pk, "kind": "volume"}


def result(caller: Caller, lab_id, operation_id, kind: str, *, wait: float = 0) -> dict:
    """Return where a read request stands: ``state`` (pending, done, failed), its ``data`` (the
    log text, the entries of a folder, a file as text or as its size) or its ``error``. ``wait``
    seconds at most for it to end (``MAX_WAIT_SECONDS``): over the caps of the waits it answers at
    once, as ``wait_operation`` does."""
    caller.require_write()
    if kind not in ("logs", "volume"):
        raise BadRequest("kind must be logs or volume.")
    crud = ReadCrud(caller.user)
    outcome = crud.result(lab_id, operation_id, kind)
    wait = max(0.0, min(float(wait), MAX_WAIT_SECONDS))
    if outcome.state == "pending" and wait > 0:
        with wait_slot(caller.user.pk) as allowed:
            if allowed:
                deadline = time.monotonic() + wait
                while outcome.state == "pending" and time.monotonic() < deadline:
                    time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
                    outcome = crud.result(lab_id, operation_id, kind)
    return serialize.read_outcome(outcome)


def take_file(caller: Caller, lab_id, operation_id) -> tuple[str, bytes]:
    """Return the name and the bytes of a finished file read, once."""
    caller.require_write()
    return ReadCrud(caller.user).take_file(lab_id, operation_id)
