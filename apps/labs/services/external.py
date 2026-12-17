"""External management networks: a lab on a Docker network of its host.

A lab is **isolated** by default: its own Docker bridge, NAT, isolation rules. An
administrator can declare on a host the Docker networks bridged to the outside
(``HostExternalNetwork``); a lab that picks one uses that subnet and gateway instead of the
host pool: no NAT, no isolation from what is on that segment, fixed addresses kept as in the
file at Import and Manage. Several labs may share one external network.

- ``set_mgmt_network``: switch a lab between isolated and an external network (while it is
  stopped or draft), keeping ``Lab.mgmt_subnet`` the subnet of the network.
- ``network_state``: what the last inventory of the host says about the Docker network.
- ``node_range``: the ``--ip-range`` of the network, where the node addresses must be.
- ``taken_addresses``: who holds each address of the network apart from the lab: gateway,
  host, the nodes of the other labs on it, the containers the inventory saw there.
- ``external_blocker``: why the lab cannot start now (network missing, address clash).
- ``matching_network``: the external network of a host named like a file's ``mgmt.network``.
"""

import ipaddress
import logging
from dataclasses import dataclass, field

from apps.hosts.models import Host, HostExternalNetwork
from apps.labs.models import Lab, Node

logger = logging.getLogger(__name__)

#: Value of the "Management network" choice for the lab's own isolated bridge.
ISOLATED = "isolated"


@dataclass
class NetworkState:
    """What the last inventory of the host says about an external network."""

    #: ``present``, ``missing`` (the daemon listed the networks, not this one) or ``unknown``
    #: (the daemon never reported its networks: an older daemon).
    status: str
    driver: str = ""
    subnet: str = ""
    #: Address of the host on the network (the Docker network gateway).
    host_address: str = ""
    #: ``--ip-range`` of the network ("" when the whole subnet, or an older daemon).
    ip_range: str = ""
    bridge: str = ""
    interfaces: list[str] = field(default_factory=list)
    masquerade: bool = False
    #: Containers attached to it: (name, address).
    containers: list[tuple[str, str]] = field(default_factory=list)
    #: The subnet the administrator declared.
    declared: str = ""
    #: ``DOCKER-USER`` rules "set by containerlab" naming the bridge (``iptables -S`` lines).
    clab_rules: list[str] = field(default_factory=list)

    @property
    def no_interface(self) -> bool:
        """True when the network is there but no host interface is a port of its bridge.

        A declared external network is bridged to the outside: without its NIC (``ens19``
        not added back after a reboot) its labs no longer reach the segment.
        """
        return self.status == "present" and not self.interfaces

    @property
    def clab_rule_commands(self) -> list[str]:
        """Return the commands that remove the containerlab rules of the bridge."""
        return [
            "sudo iptables -D " + rule.removeprefix("-A ")
            for rule in self.clab_rules
            if rule.startswith("-A DOCKER-USER ")
        ]

    @property
    def node_range(self) -> ipaddress.IPv4Network | None:
        """The ``--ip-range`` of the network, or None when the nodes may use the whole subnet.

        containerlab refuses a management address outside it ("management address ... is
        outside IP range"); Docker itself accepts one. None for a missing or unknown network
        and for a value that is not a network inside the reported subnet.
        """
        if self.status != "present" or not self.ip_range:
            return None
        try:
            block = ipaddress.IPv4Network(self.ip_range, strict=False)
            subnet = ipaddress.IPv4Network(self.subnet or self.declared, strict=False)
        except ValueError:
            return None
        return block if block.subnet_of(subnet) and block != subnet else None

    @property
    def subnet_differs(self) -> bool:
        """True when Docker reports another subnet than the declared one."""
        return self.status == "present" and bool(self.subnet) and self.subnet != self.declared


def network_state(network: HostExternalNetwork, host: Host | None = None) -> NetworkState:
    """Return what the last inventory of the host says about ``network``."""
    host = host or network.host
    if not host.docker_networks_known:
        return NetworkState("unknown", declared=network.subnet)
    item = host.docker_network(network.docker_network)
    if item is None:
        return NetworkState("missing", declared=network.subnet)
    containers = []
    for entry in item.get("containers") or []:
        if isinstance(entry, dict):
            containers.append((str(entry.get("name", "")), str(entry.get("ipv4", ""))))
    interfaces = [str(name) for name in item.get("interfaces") or [] if isinstance(name, str)]
    rules = [str(rule) for rule in item.get("clab_rules") or [] if isinstance(rule, str)]
    return NetworkState(
        "present",
        driver=str(item.get("driver", "")),
        subnet=str(item.get("subnet", "")),
        host_address=str(item.get("gateway", "")),
        ip_range=str(item.get("ip_range") or ""),
        bridge=str(item.get("bridge", "")),
        interfaces=interfaces,
        masquerade=bool(item.get("masquerade")),
        containers=sorted(containers),
        declared=network.subnet,
        clab_rules=rules,
    )


def host_networks(host: Host) -> list[HostExternalNetwork]:
    """Return the external networks of ``host``, by name."""
    return list(host.external_networks.order_by("docker_network"))


def matching_network(host: Host, docker_network: str) -> HostExternalNetwork | None:
    """Return the external network of ``host`` named ``docker_network``, or None."""
    if not docker_network:
        return None
    return host.external_networks.filter(docker_network=docker_network).first()


def set_mgmt_network(lab: Lab, network: HostExternalNetwork | None) -> None:
    """Point ``lab`` (unsaved changes, saved by the caller) at ``network`` or isolated.

    External: the lab subnet is the subnet of the network. Back to isolated: the subnet is
    allocated again from the host pool at the next start. Raises ``ValueError`` for a network
    of another host.
    """
    if network is not None and network.host_id != lab.host_id:
        raise ValueError("The external network belongs to another host.")
    if network is not None:
        lab.mgmt_external = network
        lab.mgmt_subnet = network.subnet
    elif lab.mgmt_external_id is not None:
        lab.mgmt_external = None
        lab.mgmt_subnet = ""


def _lab_container_prefixes(lab: Lab) -> tuple[str, ...]:
    """Container name prefixes of the nodes of ``lab`` (current and last deployed name)."""
    from apps.operations.services.labs import deployed_name

    return tuple({f"clab-{lab.name}-", f"clab-{deployed_name(lab)}-"})


def node_range(lab: Lab) -> ipaddress.IPv4Network | None:
    """The ``--ip-range`` the nodes of ``lab`` must use on its external network, or None."""
    if lab.mgmt_external is None:
        return None
    return network_state(lab.mgmt_external, lab.host).node_range


def taken_addresses(lab: Lab) -> dict[ipaddress.IPv4Address, str]:
    """Return who holds each address of the external network of ``lab``, apart from it.

    The gateway of the network, the address of the host on it (inventory), the management
    addresses of the nodes of the other labs on the same network (fixed, or kept from a
    run), and the addresses of the containers the inventory saw on the Docker network that
    are not nodes of ``lab``. Empty for an isolated lab.
    """
    network = lab.mgmt_external
    if network is None:
        return {}
    taken: dict[ipaddress.IPv4Address, str] = {}

    def add(value: str, holder: str) -> None:
        try:
            taken.setdefault(ipaddress.IPv4Address(value), holder)
        except ValueError:
            return

    add(network.gateway, f"the gateway of {network.docker_network}")
    state = network_state(network, lab.host)
    if state.host_address:
        add(state.host_address, f"host {lab.host.name}")
    others = (
        Node.objects.filter(lab__mgmt_external=network, mgmt_on=True, mgmt_ipv4__isnull=False)
        .exclude(lab=lab)
        .select_related("lab")
        .order_by("lab__name", "name")
    )
    for node in others:
        add(node.mgmt_ipv4, f"node {node.name} of lab {node.lab.name}")
    prefixes = _lab_container_prefixes(lab)
    for name, address in state.containers:
        if address and not name.startswith(prefixes):
            add(address, f"container {name}")
    return taken


def external_blocker(lab: Lab) -> str:
    """Return why ``lab`` cannot start on its external network now, or ``""``.

    The Docker network is missing on the host (from the last inventory; unknown when the
    daemon does not report networks: the daemon checks at deploy), or a management address of
    a node is held by the gateway, the host, another lab or a container of the network.
    """
    network = lab.mgmt_external
    if network is None:
        return ""
    state = network_state(network, lab.host)
    if state.status == "missing":
        return (
            f"The Docker network {network.docker_network} is missing on host {lab.host.name}:"
            " an administrator creates it (admin guide, external management networks), or"
            " switch the lab to an isolated management network in its settings."
        )
    if state.subnet_differs:
        return (
            f"The Docker network {network.docker_network} has the subnet {state.subnet} on"
            f" host {lab.host.name}, not {network.subnet}: an administrator fixes the external"
            " network of the host."
        )
    taken = taken_addresses(lab)
    clashes = []
    for node in lab.nodes.filter(mgmt_on=True, mgmt_ipv4__isnull=False).order_by("name"):
        try:
            address = ipaddress.IPv4Address(node.mgmt_ipv4)
        except ValueError:
            continue
        if address in taken:
            clashes.append(f"{node.name} {address} is used by {taken[address]}")
    if clashes:
        return (
            f"Management addresses already used on {network.docker_network}: "
            + "; ".join(clashes)
            + ". Change them in the studio, or stop what uses them first."
        )
    return ""
