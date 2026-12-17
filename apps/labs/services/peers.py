"""The peers of a node and which of them restart with it.

When the container of a node exited, the daemon recreates its links at the restart: each peer
gets a new interface for its end. SR Linux and linux follow it, the daemon wires a vrnetlab peer
to its VM again itself; a cEOS peer keeps its control plane on the new interface but does not
forward transit traffic over it until it restarts. The restart dialog offers to restart the
peers too, checked by default for the kinds of ``PEER_RESTART_KINDS``.
"""

from django.db.models import Q

from apps.catalog.models import Template
from apps.labs.models import Link, Node

#: Kinds that do not forward over a recreated link end until they restart (seen with cEOS on
#: ``multivendor``): checked by default in the restart dialog.
PEER_RESTART_KINDS = frozenset({Template.Kind.ARISTA_CEOS})


def link_peers(node: Node) -> list[Node]:
    """Return the other nodes linked to ``node`` that run, by name."""
    links = Link.objects.filter(Q(a_node=node) | Q(b_node=node), lab_id=node.lab_id)
    ids = {pk for pair in links.values_list("a_node_id", "b_node_id") for pk in pair}
    ids.discard(node.pk)
    return list(
        Node.objects.filter(pk__in=ids, runtime_state=Node.RuntimeState.RUNNING)
        .select_related("template")
        .order_by("name")
    )


def restarts_by_default(peer: Node) -> bool:
    """Whether the restart dialog checks ``peer`` by default."""
    return peer.template.kind in PEER_RESTART_KINDS
