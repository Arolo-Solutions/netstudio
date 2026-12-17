"""``GET /labs/<id>/ssh-config`` and ``GET /ssh-config``: the SSH client file (read access)."""

from apps.api.services.access import Caller, lab_for
from apps.gateway.services.ssh import lab_ssh_config, user_ssh_config


def lab_ssh(caller: Caller, lab_id) -> str:
    """Return the SSH client file of one lab the caller can read."""
    return lab_ssh_config(lab_for(caller, lab_id))


def all_ssh(caller: Caller) -> str:
    """Return the SSH client file of every lab the caller can read."""
    return user_ssh_config(caller.user)


def get_ssh_config(caller: Caller, lab_id=None) -> dict:
    """The MCP tool: one lab when ``lab_id`` is given, else every lab."""
    if lab_id in (None, ""):
        return {"config": all_ssh(caller), "file_name": "all.conf"}
    lab = lab_for(caller, lab_id)
    return {"config": lab_ssh_config(lab), "file_name": f"lab-{lab.pk}.conf"}
