"""Samples: recording from the heartbeat and the stats report, downsampling and purge."""

from datetime import UTC, datetime, timedelta

from django.test import TestCase

from apps.daemonapi.payloads import BadPayload
from apps.hosts.metrics.payloads import read_stats
from apps.hosts.metrics.services import compact_samples, record_host_sample, record_node_samples
from apps.hosts.models import HostSample, NodeSample
from apps.hosts.tests.metrics.helpers import enroll, make_host, running_lab, stat

GB = 1024**3
T0 = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)


class ReadStatsTests(TestCase):
    """The body of POST /stats (tests/contract/stats.json)."""

    def test_reads_containers(self):
        stats = read_stats(
            {
                "containers": [
                    {
                        "id": "a",
                        "name": "clab-x-n1",
                        "lab": "x",
                        "node": "n1",
                        "cpu_percent": 3,
                        "memory_bytes": 10,
                        "memory_limit_bytes": 20,
                    },
                    {"id": "b", "name": "clab-x-n2", "lab": "x", "memory_bytes": 5},
                ]
            }
        )
        self.assertEqual(stats[0].cpu_percent, 3.0)
        self.assertEqual(stats[0].memory_limit_bytes, 20)
        self.assertIsNone(stats[1].cpu_percent)
        self.assertIsNone(stats[1].memory_limit_bytes)
        self.assertEqual(stats[1].node, "clab-x-n2", "no node name: the container name")

    def test_refuses_bad_bodies(self):
        for body, message in (
            ({"containers": {}}, "'containers' must be a list."),
            ({"containers": [1]}, "Each item of 'containers' must be an object."),
            ({"containers": [{"lab": "x"}]}, "'memory_bytes' must be a non-negative integer."),
            ({"containers": [{"lab": "x", "memory_bytes": -1}]}, "'memory_bytes'"),
            ({"containers": [{"lab": "x", "memory_bytes": 1, "cpu_percent": "1"}]}, "number"),
            ({"containers": [{"memory_bytes": 1}]}, "'lab' is required."),
        ):
            with self.subTest(body=body), self.assertRaisesMessage(BadPayload, message):
                read_stats(body)


class HostSampleTests(TestCase):
    """One host sample a minute, from the facts of the heartbeat."""

    def setUp(self):
        self.host = make_host()
        enroll(self.host)

    def test_once_a_minute(self):
        sample = record_host_sample(self.host, T0)
        self.assertEqual(sample.cpu_percent, 41)
        self.assertEqual(sample.memory_used_bytes, 67 * GB)
        self.assertEqual(sample.disk_used_bytes, 860 * GB)
        self.assertEqual(sample.disk_total_bytes, 1800 * GB)
        self.assertIsNone(record_host_sample(self.host, T0 + timedelta(seconds=15)))
        self.assertIsNotNone(record_host_sample(self.host, T0 + timedelta(seconds=60)))
        self.assertEqual(HostSample.objects.count(), 2)

    def test_no_resources_no_sample(self):
        self.host.facts = {"docker_ok": False}
        self.assertIsNone(record_host_sample(self.host, T0))

    def test_heartbeat_records_a_sample(self):
        from apps.daemonapi.tests.helpers import REPORT, post

        response = post(self.client, "heartbeat", {**REPORT, "jobs": []}, host=self.host)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(HostSample.objects.filter(host=self.host).count(), 1)
        post(self.client, "heartbeat", {**REPORT, "jobs": []}, host=self.host)
        self.assertEqual(HostSample.objects.filter(host=self.host).count(), 1)


class NodeSampleTests(TestCase):
    """One sample per running container, matched to its NetStudio node."""

    def setUp(self):
        self.host = make_host()
        enroll(self.host)
        self.lab = running_lab(self.host)

    def test_matches_nodes_and_keeps_unmanaged(self):
        stats = [
            stat("dc-fabric", "leaf1"),
            # A short id, as some results give it.
            stat("dc-fabric", "leaf2", id="dc-fabric-leaf2"[:12]),
            stat("dc-fabric", "new-node", id="ffff"),
            stat("by-hand", "r1", id="eeee"),
        ]
        rows = record_node_samples(self.host, stats, T0)
        by_node = {row.node_name: row for row in rows}
        self.assertEqual(by_node["leaf1"].node.name, "leaf1")
        self.assertEqual(by_node["leaf2"].node.name, "leaf2")
        self.assertEqual(by_node["new-node"].lab, self.lab)
        self.assertIsNone(by_node["new-node"].node)
        self.assertIsNone(by_node["r1"].lab)
        self.assertEqual(by_node["r1"].lab_name, "by-hand")

    def test_one_report_a_minute(self):
        self.assertEqual(len(record_node_samples(self.host, [stat("dc-fabric", "leaf1")], T0)), 1)
        later = T0 + timedelta(seconds=20)
        self.assertEqual(record_node_samples(self.host, [stat("dc-fabric", "leaf1")], later), [])
        self.assertEqual(record_node_samples(self.host, [], T0 + timedelta(minutes=2)), [])

    def test_stats_endpoint(self):
        from apps.daemonapi.tests.helpers import post

        body = {
            "containers": [
                {
                    "id": "x",
                    "name": "clab-dc-fabric-leaf1",
                    "lab": "dc-fabric",
                    "node": "leaf1",
                    "memory_bytes": 7,
                }
            ]
        }
        response = post(self.client, "stats", body, host=self.host)
        self.assertEqual(response.status_code, 202)
        sample = NodeSample.objects.get()
        self.assertEqual((sample.lab, sample.node.name), (self.lab, "leaf1"))
        self.assertEqual(post(self.client, "stats", body).status_code, 401)
        bad = post(self.client, "stats", {"containers": {}}, host=self.host)
        self.assertEqual(bad.status_code, 400)


class CompactTests(TestCase):
    """Minute rows become 5-minute averages after 24 h; rows go after 7 days."""

    def setUp(self):
        self.host = make_host()
        enroll(self.host)
        self.lab = running_lab(self.host, nodes=("leaf1",))

    def _host_row(self, when, cpu):
        return HostSample.objects.create(
            host=self.host, sampled_at=when, cpu_percent=cpu, memory_used_bytes=int(cpu * 10)
        )

    def test_averages_then_purges(self):
        now = T0 + timedelta(days=2)
        old = T0  # 48 h ago: averaged
        for minute, cpu in enumerate((10, 20, 30, 40, 50, 60)):
            self._host_row(old + timedelta(minutes=minute), cpu)
        recent = self._host_row(now - timedelta(hours=1), 99)
        ancient = self._host_row(now - timedelta(days=8), 1)
        for minute in range(3):
            NodeSample.objects.create(
                host=self.host,
                lab=self.lab,
                lab_name="dc-fabric",
                node_name="leaf1",
                sampled_at=old + timedelta(minutes=minute),
                cpu_percent=None if minute else 9,
                memory_used_bytes=100 * (minute + 1),
            )

        result = compact_samples(now)

        self.assertEqual(result.host_rows, 6)
        self.assertEqual(result.node_rows, 3)
        self.assertEqual(result.deleted, 1)
        self.assertFalse(HostSample.objects.filter(pk=ancient.pk).exists())
        self.assertTrue(HostSample.objects.filter(pk=recent.pk, period=60).exists())
        averaged = list(HostSample.objects.filter(period=300).order_by("sampled_at"))
        self.assertEqual([row.sampled_at for row in averaged], [T0, T0 + timedelta(minutes=5)])
        self.assertEqual([row.cpu_percent for row in averaged], [30, 60])
        self.assertEqual(averaged[0].memory_used_bytes, 300)
        node = NodeSample.objects.get()
        self.assertEqual((node.period, node.cpu_percent, node.memory_used_bytes), (300, 9, 200))
        self.assertEqual(node.lab, self.lab)

        again = compact_samples(now)
        self.assertEqual((again.host_rows, again.node_rows, again.deleted), (0, 0, 0))

    def test_whole_buckets_only(self):
        now = T0 + timedelta(hours=24, minutes=3)  # cutoff rounds down to T0
        self._host_row(T0 - timedelta(minutes=1), 10)
        self._host_row(T0 + timedelta(minutes=1), 20)
        compact_samples(now)
        self.assertEqual(HostSample.objects.filter(period=300).count(), 1)
        self.assertEqual(HostSample.objects.filter(period=60).count(), 1)
