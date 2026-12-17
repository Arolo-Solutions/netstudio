"""Host ports of the daemon inventory: the ports bound on the host outside NetStudio.

The daemon lists the ports in use on its host with each inventory (``ports``:
``{port, protocol, holder}``). They are stored on the host (``Host.bound_ports``, replaced on
each inventory) so that ``labs.services.forwards.allocate_host_port`` skips them: a deploy
does not fail on a port taken by something else. The ports of NetStudio's own forwards are
listed too; the allocation skips those anyway. Registered by ``OperationsConfig.ready()``.
"""

import logging
from typing import Any

from apps.daemonapi.services.inventory import inventory_consumer
from apps.hosts.models import Host

logger = logging.getLogger(__name__)

#: Protocols of a port forward (``PortForward.Protocol``).
PROTOCOLS = ("tcp", "udp")


def read_bound_ports(items: list[Any]) -> list[dict[str, Any]]:
    """Return the well-formed ports of an inventory, by protocol and port; skip the others."""
    ports = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        port, protocol = item.get("port"), item.get("protocol")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            continue
        if protocol not in PROTOCOLS:
            continue
        holder = item.get("holder")
        ports[(protocol, port)] = {
            "port": port,
            "protocol": protocol,
            "holder": holder[:200] if isinstance(holder, str) else "",
        }
    return [ports[key] for key in sorted(ports)]


@inventory_consumer
def apply_inventory_ports(host: Host, inventory: dict[str, list[Any]]) -> None:
    """Store the ports in use on ``host`` from its inventory."""
    ports = read_bound_ports(inventory.get("ports") or [])
    if Host.objects.filter(pk=host.pk).exclude(bound_ports=ports).update(bound_ports=ports):
        logger.info("Host %s: %s ports in use", host.pk, len(ports))
    host.bound_ports = ports
