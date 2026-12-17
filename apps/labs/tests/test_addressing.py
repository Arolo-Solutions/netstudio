"""Addressing and host ports: subnets, node addresses, host ports, races."""

import ipaddress
import threading

from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.catalog.tests.helpers import make_template
from apps.hosts.models import HostExternalNetwork, UnmanagedLab
from apps.labs.models import Node, PortForward
from apps.labs.services.addressing import (
    AddressingError,
    NoFreeAddress,
    NoFreeSubnet,
    allocate_lab_subnet,
    allocate_node_address,
    reclaim_subnet,
)
from apps.labs.services.forwards import NoFreePort, allocate_host_port
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user

TCP, UDP = PortForward.Protocol.TCP, PortForward.Protocol.UDP


def forward(node: Node, host_port: int, protocol: str = TCP, **fields) -> PortForward:
    """Create a rule of ``node`` on ``host_port``."""
    return PortForward.objects.create(
        lab=node.lab, node=node, node_port=22, protocol=protocol, host_port=host_port, **fields
    )


class LabSubnetTests(TestCase):
    """``allocate_lab_subnet``: first free subnet of the host pool."""

    @classmethod
    def setUpTestData(cls):
        """A host with a /22 pool split into /24, and an owner."""
        cls.host = make_host(mgmt_pool="172.20.0.0/22")
        cls.owner = make_user("alice")

    def allocate(self, host=None) -> ipaddress.IPv4Network:
        """Allocate a subnet on ``host`` (the test host by default) in a transaction."""
        with transaction.atomic():
            return allocate_lab_subnet(host or self.host)

    def test_first_subnet_of_the_pool(self):
        """A host without labs gives the first /24 of its pool."""
        self.assertEqual(self.allocate(), ipaddress.ip_network("172.20.0.0/24"))

    def test_skips_subnets_of_other_labs(self):
        """Subnets of other labs of the host are skipped, the first gap is used."""
        make_lab(self.owner, self.host, "a", mgmt_subnet="172.20.0.0/24")
        make_lab(self.owner, self.host, "b", mgmt_subnet="172.20.2.0/24")
        make_lab(self.owner, self.host, "draft")
        self.assertEqual(self.allocate(), ipaddress.ip_network("172.20.1.0/24"))

    def test_other_hosts_do_not_count(self):
        """A subnet used on another host is free on this one."""
        other = make_host("lab-host-2", mgmt_pool="172.20.0.0/22")
        make_lab(self.owner, other, mgmt_subnet="172.20.0.0/24")
        self.assertEqual(self.allocate(), ipaddress.ip_network("172.20.0.0/24"))

    def test_prefix_length_of_the_host(self):
        """The host prefix length sets the size of the subnet."""
        host = make_host("lab-host-2", mgmt_pool="10.0.0.0/24", mgmt_prefix_len=26)
        make_lab(self.owner, host, mgmt_subnet="10.0.0.0/26")
        self.assertEqual(self.allocate(host), ipaddress.ip_network("10.0.0.64/26"))

    def test_skips_subnets_of_unmanaged_labs(self):
        """The management subnet of a lab found on the host outside NetStudio is skipped."""
        self.host.unmanaged_labs.create(
            name="scratch", subnet="172.20.0.0/24", seen_at=timezone.now()
        )
        self.host.unmanaged_labs.create(name="no-network", seen_at=timezone.now())
        self.assertEqual(self.allocate(), ipaddress.ip_network("172.20.1.0/24"))

    def test_overlapping_subnet_of_another_size(self):
        """A lab subnet of another size, kept after a prefix change, blocks what it overlaps."""
        make_lab(self.owner, self.host, mgmt_subnet="172.20.0.0/23")
        self.assertEqual(self.allocate(), ipaddress.ip_network("172.20.2.0/24"))

    def test_pool_full(self):
        """Every subnet used: ``NoFreeSubnet`` with the pool in the message."""
        for index in range(4):
            make_lab(self.owner, self.host, f"lab{index}", mgmt_subnet=f"172.20.{index}.0/24")
        with self.assertRaisesMessage(NoFreeSubnet, "172.20.0.0/22"):
            self.allocate()

    def test_invalid_pool(self):
        """A host without a valid IPv4 pool cannot give a subnet."""
        host = make_host("lab-host-2", mgmt_pool="fd00::/64")
        with self.assertRaises(AddressingError):
            self.allocate(host)


class ReclaimSubnetTests(TestCase):
    """``reclaim_subnet``: Manage keeps the subnet of the labs started by hand."""

    @classmethod
    def setUpTestData(cls):
        """A /22 pool; multivendor and multivendor-r4, started by hand, on 172.20.1.0/24."""
        cls.host = make_host(mgmt_pool="172.20.0.0/22")
        cls.owner = make_user("alice")
        now = timezone.now()
        cls.hand = UnmanagedLab.objects.create(
            host=cls.host, name="multivendor", subnet="172.20.1.0/24", seen_at=now
        )
        cls.r4 = UnmanagedLab.objects.create(
            host=cls.host,
            name="multivendor-r4",
            subnet="172.20.1.0/24",
            grouped_in=cls.hand,
            seen_at=now,
        )

    def reclaim(self, subnet="172.20.1.0/24", ids=None) -> ipaddress.IPv4Network:
        """Reclaim ``subnet`` for the group (both labs by default) in a transaction."""
        with transaction.atomic():
            return reclaim_subnet(self.host, subnet, ids or [self.hand.pk, self.r4.pk])

    def test_kept_when_only_the_group_uses_it(self):
        """The subnet of the labs taken over is kept, the other labs of the group included."""
        self.assertEqual(self.reclaim(), ipaddress.ip_network("172.20.1.0/24"))

    def test_lab_of_another_group_uses_it(self):
        """Another lab started by hand on the subnet: the next free one."""
        UnmanagedLab.objects.create(
            host=self.host, name="other", subnet="172.20.1.0/24", seen_at=timezone.now()
        )
        self.assertEqual(self.reclaim(), ipaddress.ip_network("172.20.0.0/24"))

    def test_lab_not_taken_over_uses_it(self):
        """r4 left out of the ids: its subnet is still in use."""
        self.assertEqual(self.reclaim(ids=[self.hand.pk]), ipaddress.ip_network("172.20.0.0/24"))

    def test_netstudio_lab_or_external_network_uses_it(self):
        """A NetStudio lab or an external network on the subnet: the next free one."""
        lab = make_lab(self.owner, self.host, "a", mgmt_subnet="172.20.1.0/24")
        self.assertEqual(self.reclaim(), ipaddress.ip_network("172.20.0.0/24"))
        lab.delete()
        HostExternalNetwork.objects.create(
            host=self.host, docker_network="ext", subnet="172.20.1.0/24", gateway="172.20.1.1"
        )
        self.assertEqual(self.reclaim(), ipaddress.ip_network("172.20.0.0/24"))

    def test_outside_the_pool_or_another_size(self):
        """Not a block of the pool, or not of the host prefix length: the first free one."""
        for subnet in ("172.31.0.0/24", "172.20.0.0/23", "", "nope"):
            with self.subTest(subnet=subnet):
                self.assertEqual(self.reclaim(subnet), ipaddress.ip_network("172.20.0.0/24"))


class NodeAddressTests(TestCase):
    """``allocate_node_address``: first free address from .11, fixed and kept ones skipped."""

    @classmethod
    def setUpTestData(cls):
        """A lab with a /24 subnet and a router template."""
        cls.host = make_host()
        cls.lab = make_lab(make_user("alice"), cls.host, mgmt_subnet="172.20.5.0/24")
        cls.template = make_template("Arista cEOS")

    def test_first_node_gets_dot_11(self):
        """``.1`` is the gateway and ``.2`` to ``.10`` are reserved: the first node gets ``.11``."""
        node = make_node(self.lab, self.template)
        self.assertEqual(allocate_node_address(self.lab, node), ipaddress.ip_address("172.20.5.11"))
        node.refresh_from_db()
        self.assertEqual(node.mgmt_ipv4, "172.20.5.11")

    def test_skips_fixed_and_kept_addresses(self):
        """Addresses held by other nodes, fixed or automatic, are skipped."""
        make_node(self.lab, self.template, "fixed", mgmt_mode="fixed", mgmt_ipv4="172.20.5.11")
        make_node(self.lab, self.template, "kept", mgmt_ipv4="172.20.5.12")
        make_node(self.lab, self.template, "far", mgmt_mode="fixed", mgmt_ipv4="172.20.5.14")
        node = make_node(self.lab, self.template, "new")
        self.assertEqual(allocate_node_address(self.lab, node), ipaddress.ip_address("172.20.5.13"))
        other = make_node(self.lab, self.template, "next")
        self.assertEqual(
            allocate_node_address(self.lab, other), ipaddress.ip_address("172.20.5.15")
        )

    def test_kept_address_is_kept(self):
        """An automatic address from a previous run stays the same."""
        make_node(self.lab, self.template, "other")
        node = make_node(self.lab, self.template, mgmt_ipv4="172.20.5.40")
        self.assertEqual(allocate_node_address(self.lab, node), ipaddress.ip_address("172.20.5.40"))

    def test_kept_address_outside_the_subnet_is_replaced(self):
        """An address that is not in the lab subnet, or in the reserved range, is reallocated."""
        node = make_node(self.lab, self.template, mgmt_ipv4="172.20.9.40")
        self.assertEqual(allocate_node_address(self.lab, node), ipaddress.ip_address("172.20.5.11"))
        node.mgmt_ipv4 = "172.20.5.3"
        self.assertEqual(allocate_node_address(self.lab, node), ipaddress.ip_address("172.20.5.11"))

    def test_fixed_address_is_returned(self):
        """A fixed address is the node's own choice, returned as is."""
        node = make_node(self.lab, self.template, mgmt_mode="fixed", mgmt_ipv4="172.20.5.200")
        self.assertEqual(
            allocate_node_address(self.lab, node), ipaddress.ip_address("172.20.5.200")
        )

    def test_subnet_full(self):
        """A /28 holds ``.11`` to ``.14`` (``.15`` is the broadcast): the fifth node gets none."""
        lab = make_lab(self.lab.owner, self.host, "small", mgmt_subnet="10.1.0.0/28")
        for index in range(4):
            node = make_node(lab, self.template, f"n{index}")
            self.assertEqual(
                allocate_node_address(lab, node), ipaddress.ip_address(f"10.1.0.{11 + index}")
            )
        with self.assertRaisesMessage(NoFreeAddress, "10.1.0.0/28"):
            allocate_node_address(lab, make_node(lab, self.template, "n4"))

    def test_lab_without_subnet(self):
        """A lab that never started has no subnet to take an address from."""
        lab = make_lab(self.lab.owner, self.host, "draft")
        with self.assertRaises(AddressingError):
            allocate_node_address(lab, make_node(lab, self.template))


class HostPortTests(TestCase):
    """``allocate_host_port``: lowest free port of the host range, per protocol."""

    @classmethod
    def setUpTestData(cls):
        """Two labs on a host with the range 20000-20004, one node each."""
        cls.host = make_host(port_range_start=20000, port_range_end=20004)
        owner = make_user("alice")
        template = make_template("Arista cEOS")
        cls.node_a = make_node(make_lab(owner, cls.host, "a"), template)
        cls.node_b = make_node(make_lab(owner, cls.host, "b"), template)

    def allocate(self, protocol: str = TCP, **kwargs) -> int:
        """Allocate a port on the test host in a transaction."""
        with transaction.atomic():
            return allocate_host_port(self.host, protocol, **kwargs)

    def test_first_port_of_the_range(self):
        """A host without rules gives the start of its range."""
        self.assertEqual(self.allocate(), 20000)

    def test_rules_of_every_lab_and_status_are_skipped(self):
        """Deployed, pending and pending removal rules of any lab keep their port."""
        forward(self.node_a, 20000, status=PortForward.Status.DEPLOYED)
        forward(self.node_b, 20001, status=PortForward.Status.PENDING_ADD)
        forward(self.node_a, 20003, status=PortForward.Status.PENDING_REMOVE)
        self.assertEqual(self.allocate(), 20002)

    def test_ports_are_per_protocol(self):
        """A port taken in tcp is free in udp."""
        forward(self.node_a, 20000, TCP)
        self.assertEqual(self.allocate(UDP), 20000)
        self.assertEqual(self.allocate(TCP), 20001)

    def test_busy_ports_are_skipped(self):
        """Ports bound outside NetStudio or already picked by the caller are skipped."""
        self.assertEqual(self.allocate(busy=[20000, 20001]), 20002)

    def test_rules_of_other_hosts_do_not_count(self):
        """A port used on another host is free on this one."""
        other = make_host("lab-host-2", port_range_start=20000, port_range_end=20004)
        lab = make_lab(self.node_a.lab.owner, other, "c")
        forward(make_node(lab, self.node_a.template), 20000)
        self.assertEqual(self.allocate(), 20000)

    def test_range_full(self):
        """Every port of the range used: ``NoFreePort`` with the range in the message."""
        for port in range(20000, 20005):
            forward(self.node_a, port)
        with self.assertRaisesMessage(NoFreePort, "20000-20004"):
            self.allocate()


class RaceTests(TransactionTestCase):
    """Two labs allocating at the same time, in two transactions on two connections."""

    def setUp(self):
        """Two labs of one host, one node each.

        The owner has no role: a ``TransactionTestCase`` flushes the role groups of the data
        migration, and allocations do not look at roles.
        """
        self.host = make_host(port_range_start=20000, port_range_end=20009)
        owner = make_user("alice", role=None)
        template = make_template("Arista cEOS")
        self.lab_a = make_lab(owner, self.host, "a")
        self.lab_b = make_lab(owner, self.host, "b")
        self.node_a = make_node(self.lab_a, template)
        self.node_b = make_node(self.lab_b, template)

    def race(self, first, second) -> dict[str, object]:
        """Run ``first`` and ``second`` in two threads, ``second`` while ``first`` holds the lock.

        Each callable gets a ``hold`` function to call once it has allocated: in the first
        thread, it waits until the second thread had the time to reach the host lock and wait
        on it. Returns the result (or the exception) of each thread.
        """
        results: dict[str, object] = {}
        allocated = threading.Event()
        release = threading.Event()

        def run(name, work, hold):
            try:
                with transaction.atomic():
                    results[name] = work(hold)
            except Exception as error:  # noqa: BLE001 - reported to the test thread
                results[name] = error
            finally:
                connection.close()

        def hold_first():
            allocated.set()
            release.wait(10)

        thread_a = threading.Thread(target=run, args=("first", first, hold_first))
        thread_b = threading.Thread(target=run, args=("second", second, lambda: None))
        thread_a.start()
        self.assertTrue(allocated.wait(10))
        thread_b.start()
        thread_b.join(0.5)
        self.assertTrue(thread_b.is_alive(), "the second allocation must wait for the host lock")
        release.set()
        thread_a.join(10)
        thread_b.join(10)
        return results

    def test_outside_a_transaction(self):
        """The host lock needs a transaction: both allocations are refused outside one."""
        with self.assertRaises(RuntimeError):
            allocate_lab_subnet(self.host)
        with self.assertRaises(RuntimeError):
            allocate_host_port(self.host, TCP)

    def test_two_labs_race_for_the_same_port(self):
        """The second lab waits for the first to save its rule, then gets the next port."""

        def add_rule(node):
            def work(hold):
                port = allocate_host_port(self.host, TCP)
                hold()
                forward(node, port)
                return port

            return work

        results = self.race(add_rule(self.node_a), add_rule(self.node_b))
        self.assertEqual(results, {"first": 20000, "second": 20001})
        self.assertEqual(
            sorted(PortForward.objects.values_list("host_port", flat=True)), [20000, 20001]
        )

    def test_two_labs_race_for_the_same_subnet(self):
        """The second lab to start waits for the first to store its subnet, then gets the next."""

        def start(lab):
            def work(hold):
                subnet = allocate_lab_subnet(self.host)
                hold()
                lab.mgmt_subnet = str(subnet)
                lab.save(update_fields=["mgmt_subnet", "updated_at"])
                return str(subnet)

            return work

        results = self.race(start(self.lab_a), start(self.lab_b))
        self.assertEqual(results, {"first": "172.20.0.0/24", "second": "172.20.1.0/24"})
