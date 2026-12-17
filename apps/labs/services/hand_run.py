"""Labs started by hand that a NetStudio lab was made from, or shares a name with.

Manage copies a lab started by hand into a NetStudio lab, then the NetStudio lab is deployed
once on its own: the containers started by hand are never taken over. Until the owner stops
them (``containerlab destroy``), the lab page says so; and a NetStudio lab that has the same
name as a lab started by hand on its host cannot start, because the deploy would destroy the
containers of that name first (``lab.deploy``). For the same reason ``lab.destroy`` is
never sent under the name of a lab started by hand: a stop is refused,
a delete or a force stop goes on without it (``destroy_conflict``).
"""

import ipaddress

from apps.hosts.models import UnmanagedLab
from apps.labs.models import Lab


def destroy_command(hand_run: UnmanagedLab) -> str:
    """Return the command that stops ``hand_run`` on its host."""
    if hand_run.topology_file:
        return f"containerlab destroy -t {hand_run.topology_file}"
    return f"containerlab destroy --name {hand_run.name}"


def hand_run_labs(lab: Lab) -> list[UnmanagedLab]:
    """Return the labs started by hand that still run on the host of ``lab`` and are copied
    in it (Manage), by name."""
    return list(UnmanagedLab.objects.filter(host_id=lab.host_id, managed_as=lab).order_by("name"))


def same_name_conflict(lab: Lab) -> str:
    """Return why ``lab`` cannot start while a lab started by hand has its name, or ``""``."""
    hand_run = UnmanagedLab.objects.filter(host_id=lab.host_id, name=lab.name).first()
    if hand_run is None:
        return ""
    return (
        f"A lab started by hand with the same name, {lab.name}, runs on the host: the start"
        f" would remove its containers. Stop it first ({destroy_command(hand_run)}), or"
        " rename this lab in its settings."
    )


def subnet_conflict(lab: Lab) -> str:
    """Return why ``lab`` cannot start while a lab started by hand uses its management subnet
    (kept by Manage), or ``""``: the two bridges would overlap."""
    subnet = _network(lab.mgmt_subnet)
    if subnet is None:
        return ""
    for hand_run in UnmanagedLab.objects.filter(host_id=lab.host_id).exclude(subnet=""):
        other = _network(hand_run.subnet)
        if other is not None and subnet.overlaps(other):
            return (
                f"The lab started by hand {hand_run.name} still uses the subnet {subnet} on the"
                f" host. Stop it first ({destroy_command(hand_run)})."
            )
    return ""


def start_conflict(lab: Lab) -> str:
    """Return why a lab started by hand stops ``lab`` from starting, or ``""``."""
    return same_name_conflict(lab) or subnet_conflict(lab)


def _network(value: str) -> ipaddress.IPv4Network | None:
    """Return ``value`` as an IPv4 network, or None."""
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None
    return network if isinstance(network, ipaddress.IPv4Network) else None


def destroy_conflict(lab: Lab, name: str) -> str:
    """Return why ``lab.destroy`` of ``name`` must not be sent to the host of ``lab``, or "".

    ``name`` is the containerlab name the lab was deployed with. A lab started by hand under
    that name would lose its containers: containerlab destroys by lab name.
    """
    hand_run = UnmanagedLab.objects.filter(host_id=lab.host_id, name=name).first()
    if hand_run is None:
        return ""
    return (
        f"A lab started by hand with the same name, {name}, runs on the host: stopping"
        f" {lab.name} would remove its containers too. Stop it first"
        f" ({destroy_command(hand_run)})."
    )


def hand_run_callout(lab: Lab) -> dict | None:
    """Return what the lab page says about the labs started by hand ``lab`` was copied from.

    None when none of them is left on the host. ``same_name`` is True when one has the name
    of ``lab``: its start is refused until it is stopped (``same_name_conflict``).
    """
    labs = hand_run_labs(lab)
    if not labs:
        return None
    return {
        "labs": labs,
        "commands": [destroy_command(hand_run) for hand_run in labs],
        "same_name": any(hand_run.name == lab.name for hand_run in labs),
    }
