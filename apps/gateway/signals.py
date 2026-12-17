"""Receivers of the lab gateway: what changes the routes.

Each one only asks for a sync (``tasks.request_sync``): the task reads everything again. A
route depends on a web forward, its node's name, its lab (state, host) and the host's address;
no access check, so shares, teams and users do not count. A save limited to
fields the gateway does not read (``update_fields``: a daemon heartbeat on the host) asks for
nothing: those happen every few seconds.
"""

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.gateway.tasks import request_sync
from apps.hosts.models import Host
from apps.labs.models import Lab, Node, PortForward
from apps.labs.signals import forwards_settled, lab_state_changed

#: Models whose rows change a route, with the fields the gateway reads (None: any field). The
#: state of a lab is written by ``Lab.transition_to`` only, which sends ``lab_state_changed``.
WATCHED = {
    PortForward: None,
    Node: {"name"},
    Lab: {"host", "host_id"},
    Host: {"address", "public_address"},
}


def _saved(sender, update_fields=None, **kwargs) -> None:
    """Ask for a sync unless the save touched only fields the gateway does not read."""
    fields = WATCHED[sender]
    if fields is None or update_fields is None or fields & set(update_fields):
        request_sync()


def _deleted(sender, **kwargs) -> None:
    """Ask for a sync: a deleted row may have been a route."""
    request_sync()


for model in WATCHED:
    post_save.connect(_saved, sender=model, dispatch_uid=f"gateway_saved_{model.__name__}")
    post_delete.connect(_deleted, sender=model, dispatch_uid=f"gateway_deleted_{model.__name__}")


@receiver(lab_state_changed, dispatch_uid="gateway_lab_state")
def state_changed(sender, **kwargs) -> None:
    """A lab started, stopped or paused: its routes appear or go."""
    request_sync()


@receiver(forwards_settled, dispatch_uid="gateway_forwards_settled")
def forwards_changed(sender, **kwargs) -> None:
    """Forwards became deployed or went with a deployment result (``QuerySet.update``)."""
    request_sync()
