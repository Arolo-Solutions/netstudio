"""Management addressing of the labs: one subnet per lab, one address per node.

- ``allocate_lab_subnet(host)``: first free ``/mgmt_prefix_len`` of the host pool, skipping
  the subnets of the unmanaged labs of the host too. The caller stores it in
  ``Lab.mgmt_subnet`` at the first start; it stays until the lab is deleted, so it is
  never allocated again for that lab. ``reserve_subnet_for(host, addresses)``: the subnet of
  an imported lab, reserved at the import.
- ``allocate_node_address(lab, node)``: first free address from ``.11`` upward (``.1`` is the
  gateway, ``.2`` to ``.10`` are reserved), skipping the addresses other nodes hold (fixed or
  kept from a previous run). The address is stored on the node, so it is kept from one run to
  the next.
- ``move_into`` and ``old_addresses``: the re-addressing of an import or of Manage (same last
  byte in the lab subnet) and the configurations that still hold an old address.

Both run inside the caller's transaction: the subnet allocation locks the host row, so two labs
of the host starting together cannot get the same subnet (``SELECT ... FOR UPDATE``, released
when the caller's transaction ends, after it has stored the subnet).
"""

import ipaddress
import logging
import re

from django.db import transaction

from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.labs.services.external import node_range, taken_addresses

logger = logging.getLogger(__name__)

#: Offset of the first address given to a node: ``.1`` gateway, ``.2`` to ``.10`` reserved.
FIRST_NODE_OFFSET = 11


class AddressingError(Exception):
    """No subnet or no address can be allocated; the message is shown to the user."""


class NoFreeSubnet(AddressingError):
    """Every subnet of the host pool is used by a lab."""


class NoFreeAddress(AddressingError):
    """Every node address of the lab subnet is used."""


def lock_host(host: Host) -> Host:
    """Lock the row of ``host`` until the end of the caller's transaction, and return it.

    Raises ``RuntimeError`` outside a transaction: the lock would be released at once and two
    callers could allocate the same value.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Allocations on a host run inside transaction.atomic().")
    return Host.objects.select_for_update().get(pk=host.pk)


def _network(value: str) -> ipaddress.IPv4Network | None:
    """Return ``value`` as an IPv4 network, or None when it is empty or not one."""
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None
    return network if isinstance(network, ipaddress.IPv4Network) else None


def _used_subnets(host: Host, unmanaged_kept=()) -> list[ipaddress.IPv4Network]:
    """Return the subnets of the labs, of the unmanaged labs and of the external management
    networks of ``host`` (a lab bridge must not overlap them either).

    ``unmanaged_kept``: ids of unmanaged labs left out (the ones a Manage copies).
    """
    values = [
        *Lab.objects.filter(host=host)
        .exclude(mgmt_subnet="")
        .values_list("mgmt_subnet", flat=True),
        *host.unmanaged_labs.exclude(subnet="")
        .exclude(pk__in=list(unmanaged_kept))
        .values_list("subnet", flat=True),
        *host.external_networks.values_list("subnet", flat=True),
    ]
    return [network for value in values if (network := _network(value)) is not None]


def allocate_lab_subnet(host: Host, avoid=()) -> ipaddress.IPv4Network:
    """Return the first ``/mgmt_prefix_len`` of the pool of ``host`` that no lab uses.

    A candidate is skipped when it overlaps the subnet of any lab of the host (subnets of
    another size, kept after a change of the prefix length, included), or the management
    subnet of an unmanaged lab the daemon inventory found there. Locks the host row:
    call it inside ``transaction.atomic()`` and store the subnet in the same transaction.
    Raises ``NoFreeSubnet`` when the pool is full, ``AddressingError`` when the host has no
    valid pool. ``avoid``: more subnets to skip (the block a lab not started yet will take).
    """
    host = lock_host(host)
    pool = host.mgmt_network
    if pool is None or pool.prefixlen > host.mgmt_prefix_len:
        raise AddressingError(f"Host {host.name} has no valid management subnet pool.")
    used = [*_used_subnets(host), *avoid]
    for candidate in pool.subnets(new_prefix=host.mgmt_prefix_len):
        if not any(candidate.overlaps(network) for network in used):
            logger.info("Host %s: management subnet %s allocated", host.pk, candidate)
            return candidate
    raise NoFreeSubnet(
        f"Every /{host.mgmt_prefix_len} of the pool {pool} of host {host.name} is used by a lab."
    )


def reserve_subnet_for(host: Host, addresses: list[str], avoid=()) -> ipaddress.IPv4Network:
    """Return the subnet an imported lab with the fixed ``addresses`` gets on ``host``.

    The block of the host pool that holds every address, when they are all in one block that
    no lab of the host uses (an exported lab imported on another host keeps its addresses, as
    at a first start); otherwise ``allocate_lab_subnet``. Same lock and errors as that one.
    ``avoid``: more subnets to skip, as for ``allocate_lab_subnet``.
    """
    host = lock_host(host)
    pool = host.mgmt_network
    blocks = set()
    for value in addresses:
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            blocks.add(None)
            continue
        if pool is None or address not in pool or pool.prefixlen > host.mgmt_prefix_len:
            blocks.add(None)
        else:
            blocks.add(ipaddress.IPv4Network(f"{address}/{host.mgmt_prefix_len}", strict=False))
    if len(blocks) == 1 and None not in blocks:
        (block,) = blocks
        if not any(block.overlaps(network) for network in [*_used_subnets(host), *avoid]):
            logger.info("Host %s: management subnet %s reserved", host.pk, block)
            return block
    return allocate_lab_subnet(host, avoid)


def reclaim_subnet(host: Host, subnet: str, unmanaged_ids) -> ipaddress.IPv4Network:
    """Return the subnet a lab made by Manage gets on ``host``.

    ``subnet``, the management subnet of the labs started by hand ``unmanaged_ids``, when it is
    a ``/mgmt_prefix_len`` block of the host pool that nothing else uses (another lab, another
    unmanaged lab, an external network): the nodes keep their addresses. Otherwise
    ``allocate_lab_subnet``. Same lock and errors as that one.
    """
    host = lock_host(host)
    pool = host.mgmt_network
    block = _network(subnet)
    if (
        pool is not None
        and block is not None
        and block.prefixlen == host.mgmt_prefix_len
        and block.subnet_of(pool)
        and not any(block.overlaps(net) for net in _used_subnets(host, unmanaged_ids))
    ):
        logger.info("Host %s: management subnet %s kept from a lab started by hand", host.pk, block)
        return block
    return allocate_lab_subnet(host)


def move_into(subnet: ipaddress.IPv4Network, old: str) -> str:
    """Return ``old`` moved into ``subnet`` with the same host part, or "" when not usable.

    Not usable: not an address, or the network, gateway (``.1``) or broadcast address there.
    """
    try:
        address = ipaddress.IPv4Address(old)
    except ValueError:
        return ""
    offset = int(address) & int(subnet.hostmask)
    if offset in (0, 1) or offset == int(subnet.hostmask):
        return ""
    return str(subnet.network_address + offset)


#: An IPv4 address in a configuration, not part of a longer dotted number.
_IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.]*\d)")


def old_addresses(
    text: str, old_subnet: ipaddress.IPv4Network | None, known: set[str]
) -> list[str]:
    """Return the addresses of ``text`` in ``old_subnet`` or in ``known``, sorted.

    A plain text search, for the configurations that still hold a management address the lab
    no longer uses: NetStudio never rewrites them.
    """
    found = set()
    for match in _IPV4.finditer(text):
        try:
            address = ipaddress.IPv4Address(match.group(1))
        except ValueError:
            continue
        if str(address) in known or (old_subnet is not None and address in old_subnet):
            found.add(address)
    return [str(address) for address in sorted(found)]


def allocate_node_address(lab: Lab, node: Node) -> ipaddress.IPv4Address:
    """Return the management address of ``node`` in the subnet of ``lab``, stored on the node.

    - A fixed address is returned as is (its checks are topology validation).
    - An automatic address kept from a previous run is returned again when it is still in the
      subnet, at ``.11`` or above, and not held by another node.
    - Otherwise the first address from ``.11`` upward that no other node of the lab holds is
      stored in ``node.mgmt_ipv4`` and returned.

    On an external management network the addresses held by its gateway, the host,
    the nodes of the other labs on it and the containers the inventory saw there are skipped
    too (``external.taken_addresses``), the kept one included. When the Docker network has an
    ``--ip-range``, the address is taken in it, from its first address, and a kept one outside
    it is replaced: containerlab refuses a management address outside the range.

    Raises ``AddressingError`` when the lab has no subnet yet, ``NoFreeAddress`` when the
    subnet (or the range) is full.
    """
    subnet = _network(lab.mgmt_subnet)
    if subnet is None:
        raise AddressingError(f"Lab {lab.name} has no management subnet yet.")
    if node.mgmt_mode == Node.MgmtMode.FIXED and node.mgmt_ipv4:
        return ipaddress.IPv4Address(node.mgmt_ipv4)
    taken = {
        ipaddress.IPv4Address(value)
        for value in Node.objects.filter(lab=lab, mgmt_ipv4__isnull=False)
        .exclude(pk=node.pk)
        .values_list("mgmt_ipv4", flat=True)
    }
    first = subnet.network_address + FIRST_NODE_OFFSET
    last = subnet.broadcast_address - 1
    where = str(subnet)
    if lab.is_external_mgmt:
        taken |= set(taken_addresses(lab))
        if (block := node_range(lab)) is not None:
            first = max(first, block.network_address)
            last = min(last, block.broadcast_address)
            where = f"the address range {block} of {lab.mgmt_external.docker_network}"
    if node.mgmt_ipv4:
        kept = ipaddress.IPv4Address(node.mgmt_ipv4)
        if kept in subnet and first <= kept <= last and kept not in taken:
            return kept
    address = first
    while address <= last:
        if address not in taken:
            node.mgmt_ipv4 = str(address)
            node.save(update_fields=["mgmt_ipv4", "updated_at"])
            return address
        address += 1
    raise NoFreeAddress(f"No free management address left in {where} for lab {lab.name}.")
