"""Share actions: who opens a lab. Reading needs read access, changing admin access.

The rules and the writes are ``ShareCrud`` (``labs.services.share_crud``), the same
the Shares panel of the UI uses.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.core.errors import NotFound
from apps.labs.services.access import lab_for
from apps.labs.services.share_crud import ShareCrud


def get(caller: Caller, lab_id) -> dict:
    """Return the Everyone access and the user and team shares of a lab."""
    lab, shares = ShareCrud(caller.user).list(lab_id)
    return {
        "everyone_access": lab.everyone_access or None,
        "shares": [serialize.share_row(share) for share in shares],
    }


def put(caller: Caller, lab_id, data: dict) -> dict:
    """Replace the shares of a lab (admin access): ``everyone_access`` (null for selected
    users and teams only) and ``shares`` (``[{target: "user:<id>"|"team:<id>", access}]``).
    Shares not listed are removed; the change is all or nothing."""
    caller.require_write()
    lab = ShareCrud(caller.user).replace(lab_id, data)
    return _after(caller, lab.pk)


def _after(caller: Caller, lab_id) -> dict:
    """The shares after a change, or ``{"shares": None}`` when the caller no longer reads the
    lab (it removed its own access)."""
    return get(caller, lab_id) if _still_reads(caller, lab_id) else {"shares": None}


def set_everyone(caller: Caller, lab_id, data: dict) -> dict:
    """Open the lab to everyone at ``everyone_access`` (read, write, admin), or to the listed
    users and teams only (null), as the Everyone choice of the Shares panel."""
    caller.require_write()
    ShareCrud(caller.user).set_mode(lab_id, data)
    return _after(caller, lab_id)


def add(caller: Caller, lab_id, data: dict) -> dict:
    """Share the lab with a user or a team (``target``: ``user:<id>`` or ``team:<id>``) at
    ``access``, as Add of the Shares panel."""
    caller.require_write()
    share = ShareCrud(caller.user).add(lab_id, data)
    return {"share": serialize.share_row(share), **_after(caller, lab_id)}


def set_access(caller: Caller, lab_id, share_id, data: dict) -> dict:
    """Change the access a share gives (``access``)."""
    caller.require_write()
    ShareCrud(caller.user).set_access(lab_id, share_id, data)
    return _after(caller, lab_id)


def remove(caller: Caller, lab_id, share_id) -> dict:
    """Remove one share."""
    caller.require_write()
    name = ShareCrud(caller.user).remove(lab_id, share_id)
    return {"removed": name, **_after(caller, lab_id)}


def _still_reads(caller: Caller, lab_id: int) -> bool:
    """True when the caller can still read the lab after a change of its shares."""
    try:
        lab_for(caller.user, lab_id)
    except NotFound:
        return False
    return True
