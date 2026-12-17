"""Docker networks of the daemon inventory: the external management networks.

The daemon lists the Docker networks of its host that NetStudio did not create
(``networks``: ``{name, driver, subnet, gateway, bridge, interfaces, masquerade,
containers, clab_rules}``; ``clab_rules`` are the ``DOCKER-USER`` rules "set by containerlab"
that name the bridge). They are stored on the host
(``Host.docker_networks``, replaced on each inventory) so that the host page shows whether
each external network the administrator declared exists, and the start of a lab on one
checks it and the addresses its containers hold. A daemon that does not send ``networks``
leaves the stored value alone (unknown). Registered by ``OperationsConfig.ready()``.
"""

import ipaddress
import logging
import re
from typing import Any

from apps.daemonapi.services.inventory import inventory_consumer
from apps.hosts.models import Host

logger = logging.getLogger(__name__)

#: Most containers kept per network (the start check and the host page need the addresses).
MAX_CONTAINERS = 1000

#: Most containerlab rules kept per network, and what one must look like (``iptables -S``):
#: the host page turns it into an ``iptables -D`` command, so nothing else gets through.
MAX_RULES = 20
_RULE = re.compile(r'^-A DOCKER-USER [A-Za-z0-9 _.,:/"=+-]{1,240}$')


def _text(item: dict, key: str, limit: int = 128) -> str:
    """Return the string ``key`` of ``item``, cut to ``limit``, or ``""``."""
    value = item.get(key)
    return value[:limit] if isinstance(value, str) else ""


def _address(value: Any) -> str:
    """Return ``value`` when it is an IPv4 address, else ``""``."""
    try:
        return str(ipaddress.IPv4Address(value)) if isinstance(value, str) and value else ""
    except ValueError:
        return ""


def read_networks(items: list[Any]) -> list[dict[str, Any]]:
    """Return the well-formed networks of an inventory, by name; skip the others."""
    networks = {}
    for item in items:
        if not isinstance(item, dict) or not _text(item, "name"):
            continue
        containers = []
        for entry in item.get("containers") or []:
            if isinstance(entry, dict) and _text(entry, "name"):
                containers.append(
                    {"name": _text(entry, "name"), "ipv4": _address(entry.get("ipv4"))}
                )
        interfaces = [name[:32] for name in item.get("interfaces") or [] if isinstance(name, str)]
        rules = [
            rule
            for rule in item.get("clab_rules") or []
            if isinstance(rule, str) and _RULE.match(rule)
        ][:MAX_RULES]
        networks[_text(item, "name")] = {
            "name": _text(item, "name"),
            "driver": _text(item, "driver", 32),
            "subnet": _text(item, "subnet", 64),
            "gateway": _address(item.get("gateway")),
            "bridge": _text(item, "bridge", 32),
            "interfaces": sorted(interfaces),
            "masquerade": item.get("masquerade") is True,
            "containers": sorted(containers, key=lambda c: c["name"])[:MAX_CONTAINERS],
            "clab_rules": rules,
        }
    return [networks[name] for name in sorted(networks)]


@inventory_consumer
def apply_inventory_networks(host: Host, inventory: dict[str, list[Any]]) -> None:
    """Store the Docker networks of ``host`` from its inventory, when the daemon sent them."""
    if "networks" not in inventory:
        return
    networks = read_networks(inventory["networks"])
    # Compared in Python: a SQL comparison with the null of a host never reported is null.
    stored = Host.objects.filter(pk=host.pk).values_list("docker_networks", flat=True).first()
    if stored != networks:
        Host.objects.filter(pk=host.pk).update(docker_networks=networks)
        logger.info("Host %s: %s Docker networks", host.pk, len(networks))
    host.docker_networks = networks
