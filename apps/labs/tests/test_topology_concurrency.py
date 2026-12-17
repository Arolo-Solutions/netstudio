"""Two saves at the same time: optimistic locking and host ports, on real transactions."""

import threading

from django.db import connection
from django.test import TransactionTestCase

from apps.labs.models import Lab, PortForward
from apps.labs.services.topology import TopologyConflict, save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import make_templates, node, payload, two_routers


def run_together(*calls) -> list:
    """Run ``calls`` in threads released at the same time; return each result or exception."""
    barrier = threading.Barrier(len(calls))
    results: list = [None] * len(calls)

    def worker(index: int, call) -> None:
        try:
            barrier.wait()
            results[index] = call()
        except Exception as error:  # noqa: BLE001 - the test inspects it
            results[index] = error
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=item) for item in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


class ConcurrentSaveTests(TransactionTestCase):
    """Each save runs in its own connection and transaction."""

    def setUp(self) -> None:
        """A draft lab and the templates.

        The owner has no role: a ``TransactionTestCase`` flushes the role groups of the data
        migration (no ``serialized_rollback``, as ``test_addressing.RaceTests``: mixing both
        settings inserts the content types twice), and ``save_topology`` does not look at roles.
        """
        make_templates()
        self.owner = make_user("alice", role=None)
        self.host = make_host()
        self.lab = make_lab(self.owner, self.host)

    def test_two_people_saving_the_same_version(self) -> None:
        """Both edited version 0: one save wins, the other gets ``TopologyConflict``."""
        first = two_routers()
        second = payload([node("new-1", "other")])
        results = run_together(
            lambda: save_topology(Lab.objects.get(pk=self.lab.pk), first, self.owner, 0),
            lambda: save_topology(Lab.objects.get(pk=self.lab.pk), second, self.owner, 0),
        )
        conflicts = [r for r in results if isinstance(r, TopologyConflict)]
        saved = [r for r in results if not isinstance(r, Exception)]
        self.assertEqual((len(saved), len(conflicts)), (1, 1), results)
        self.assertEqual(conflicts[0].current, 1)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.topology_version, 1)
        names = set(self.lab.nodes.values_list("name", flat=True))
        self.assertIn(names, ({"spine1", "leaf1"}, {"other"}))

    def test_two_labs_get_different_host_ports(self) -> None:
        """Two labs of one host allocating a port at the same time get different ports."""
        other = make_lab(self.owner, self.host, "other")
        rule = {"id": "new-2", "node_port": 22, "protocol": "tcp", "host_port": None}
        data = payload([node("new-1", "r1", forwards=[rule])])
        results = run_together(
            lambda: save_topology(Lab.objects.get(pk=self.lab.pk), data, self.owner, 0),
            lambda: save_topology(Lab.objects.get(pk=other.pk), data, self.owner, 0),
        )
        self.assertFalse([r for r in results if isinstance(r, Exception)], results)
        ports = sorted(PortForward.objects.values_list("host_port", flat=True))
        self.assertEqual(ports, [20000, 20001])
