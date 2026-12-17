"""Access tab actions: access information, port forward rules and logins of a lab.

The rules and the writes are ``ForwardCrud`` (``labs.services.forward_crud``), the same
the Access tab of the UI uses.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.gateway.services.display import lab_gateways
from apps.labs.services.crud import LabCrud
from apps.labs.services.forward_crud import ForwardCrud
from apps.labs.services.login_crud import LoginCrud
from apps.labs.services.node_login import login_effect


def get(caller: Caller, lab_id) -> dict:
    """Return the access information of a lab (read access): rules and logins."""
    return serialize.lab_access(LabCrud(caller.user).get(lab_id))


def add_forward(caller: Caller, lab_id, data: dict) -> dict:
    """Add a port forward rule, with the checks of the add dialog. ``node`` is a
    node name or id; ``host_port`` null allocates one. On a deployed lab the rule is pending
    until the next start or Apply now."""
    caller.require_write()
    change = ForwardCrud(caller.user).add(lab_id, data)
    lab = LabCrud(caller.user).get(lab_id)
    return {
        "forward": serialize.forward_row(
            change.added[0], lab.host.shown_address, lab_gateways(lab)
        ),
        "pending": change.pending,
    }


def set_forward_web(caller: Caller, lab_id, forward_id, web) -> dict:
    """Say whether a rule is a web app of the lab gateway (``none``, ``http``, ``https``), at
    once, in any lab state (``ForwardCrud.set_web``)."""
    caller.require_write()
    rule = ForwardCrud(caller.user).set_web(lab_id, forward_id, web)
    lab = LabCrud(caller.user).get(lab_id)
    return {"forward": serialize.forward_row(rule, lab.host.shown_address, lab_gateways(lab))}


def remove_forward(caller: Caller, lab_id, forward_id) -> dict:
    """Remove a rule: deleted, or ``pending_remove`` on a deployed lab."""
    caller.require_write()
    rule, pending = ForwardCrud(caller.user).remove(lab_id, forward_id)
    return {"removed": rule.pk, "pending": pending}


def discard_forward(caller: Caller, lab_id, forward_id) -> dict:
    """Put the pending change of one rule back as it is deployed: a rule added and
    not yet published is deleted, a rule removed and still deployed is back."""
    caller.require_write()
    rule, status = ForwardCrud(caller.user).discard(lab_id, forward_id)
    return {"forward": rule.pk, "was": status}


def discard_forwards(caller: Caller, lab_id) -> dict:
    """Discard every pending rule change of the lab: the number discarded."""
    caller.require_write()
    return {"discarded": ForwardCrud(caller.user).discard_all(lab_id)}


def set_node_login(caller: Caller, lab_id, node, data: dict) -> dict:
    """Change the login NetStudio signs in to a node with (``username``, ``password``; empty:
    the template login), in any lab state, as the login dialog of the Nodes tab
    (``LoginCrud.set_node``). The password is never returned."""
    caller.require_write()
    change = LoginCrud(caller.user).set_node(lab_id, node, data)
    return {
        "node": change.node.name,
        "username": change.node.credentials_username,
        "changed": change.changed,
        "effect": login_effect(change.node.lab),
    }


def set_instance_login(caller: Caller, lab_id, instance, data: dict) -> dict:
    """Change the login shown for a stack instance (``username``, ``password``; empty: the
    login of the stack), in any lab state (``LoginCrud.set_instance``). The password is never
    returned."""
    caller.require_write()
    change = LoginCrud(caller.user).set_instance(lab_id, instance, data)
    return {
        "instance": change.instance.name,
        "username": change.instance.login_username,
        "changed": change.changed,
    }
