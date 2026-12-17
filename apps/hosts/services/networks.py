"""External management networks of a host as the Settings tab lists them: each declared one
with its state on the host and its labs, and the Docker networks not declared yet."""

from apps.hosts.models import Host
from apps.labs.services.external import network_state


def external_network_rows(host: Host) -> list[dict]:
    """Return each external network of ``host`` with its state on the host and its labs."""
    return [
        {
            "network": network,
            "state": network_state(network, host),
            "labs": list(network.labs.order_by("name")),
        }
        for network in host.external_networks.order_by("docker_network")
    ]


def undeclared_networks(host: Host) -> list[dict]:
    """Return the Docker networks the last inventory reported that are not declared yet."""
    declared = set(host.external_networks.values_list("docker_network", flat=True))
    return [
        item
        for item in host.docker_networks or []
        if isinstance(item, dict) and item.get("name") not in declared
    ]
