"""Chart series, use by lab, and the views that serve them."""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.hosts.metrics.services import (
    RangeError,
    get_window,
    host_lab_series,
    host_series,
    host_usage,
    lab_series,
    lab_usage,
)
from apps.hosts.metrics.services.samples import bucket_start
from apps.hosts.models import HostSample, NodeSample
from apps.hosts.tests.helpers import HTMX
from apps.hosts.tests.metrics.helpers import enroll, make_host, make_user, running_lab


class SeriesTests(TestCase):
    """Averages per step, a break where the host did not report."""

    def setUp(self):
        self.host = make_host()
        enroll(self.host)
        self.now = bucket_start(timezone.now(), 60) + timedelta(seconds=30)

    def _sample(self, minutes_ago, cpu, **fields):
        return HostSample.objects.create(
            host=self.host,
            sampled_at=self.now - timedelta(minutes=minutes_ago),
            cpu_percent=cpu,
            memory_used_bytes=fields.get("memory", 100),
            memory_total_bytes=1000,
            disk_used_bytes=50,
            disk_total_bytes=500,
        )

    def test_host_series_with_gap(self):
        self._sample(10, 10)
        self._sample(9, 30)
        self._sample(5, 50)
        self._sample(90, 99)  # out of the hour
        data = host_series(self.host, "1h", self.now)
        self.assertEqual((data["range"], data["step"]), ("1h", 60))
        values = [point[1] for point in data["cpu"]]
        self.assertEqual(values, [10, 30, None, 50])
        self.assertEqual(data["memory_total"], 1000)
        self.assertEqual(data["disk_total"], 500)
        self.assertEqual(data["cpu_count"], 32)

    def test_steps_average(self):
        for minutes in range(10):
            self._sample(minutes + 1, minutes)
        data = host_series(self.host, "24h", self.now)
        self.assertEqual(data["step"], 300)
        self.assertLessEqual(len(data["cpu"]), 3)
        self.assertAlmostEqual(
            sum(p[1] for p in data["cpu"] if p[1] is not None) / len(data["cpu"]), 4.5, delta=2
        )

    def test_unknown_range_is_the_hour(self):
        self.assertEqual(host_series(self.host, "1y", self.now)["range"], "1h")

    def test_lab_series_sums_nodes(self):
        lab = running_lab(self.host)
        for node, cpu in (("leaf1", 20), ("leaf2", None)):
            NodeSample.objects.create(
                host=self.host,
                lab=lab,
                lab_name=lab.name,
                node_name=node,
                sampled_at=self.now - timedelta(minutes=2),
                cpu_percent=cpu,
                memory_used_bytes=300,
            )
        data = lab_series(lab, "1h", self.now)
        self.assertEqual([p[1] for p in data["cpu"]], [20])
        self.assertEqual([p[1] for p in data["memory"]], [600])
        # One series per node, on the times of the total; no limit when a node has none.
        self.assertEqual([n["name"] for n in data["nodes"]], ["leaf1", "leaf2"])
        self.assertEqual([p[1] for p in data["nodes"][0]["cpu"]], [20])
        self.assertEqual([p[1] for p in data["nodes"][1]["cpu"]], [None])
        self.assertEqual([p[1] for p in data["memory_limit"]], [None])

    def _node(self, lab, node, minutes_ago, memory=300, limit=1000, lab_name=None, cpu=10.0):
        return NodeSample.objects.create(
            host=self.host,
            lab=lab,
            lab_name=lab_name or lab.name,
            node_name=node,
            sampled_at=self.now - timedelta(minutes=minutes_ago),
            cpu_percent=cpu,
            memory_used_bytes=memory,
            memory_limit_bytes=limit,
        )

    def test_lab_series_nodes_aligned_and_limit(self):
        """A node missing at a time is None there; the limit is the sum of the node limits."""
        lab = running_lab(self.host)
        self._node(lab, "leaf1", 3)
        self._node(lab, "leaf2", 3, limit=2000)
        self._node(lab, "leaf1", 2)
        data = lab_series(lab, "1h", self.now)
        self.assertEqual([p[1] for p in data["memory_limit"]], [3000, 1000])
        times = [p[0] for p in data["cpu"]]
        for node in data["nodes"]:
            self.assertEqual([p[0] for p in node["memory"]], times)
        self.assertEqual([p[1] for p in data["nodes"][1]["memory"]], [300, None])

    def test_host_series_by_lab(self):
        """One series per lab: CPU in % of the host (32 cores), unmanaged labs after."""
        lab = running_lab(self.host)
        self._sample(2, 10)
        self._node(lab, "leaf1", 2, cpu=32)
        self._node(lab, "leaf2", 2, cpu=32)
        self._node(None, "r1", 2, lab_name="by-hand", cpu=16)
        labs = host_series(self.host, "1h", self.now)["labs"]
        self.assertEqual(
            [(lab["name"], lab["unmanaged"]) for lab in labs],
            [
                ("dc-fabric", False),
                ("by-hand", True),
            ],
        )
        self.assertEqual([p[1] for p in labs[0]["cpu"]], [2])
        self.assertEqual([p[1] for p in labs[0]["memory"]], [600])
        self.assertEqual([p[1] for p in labs[1]["cpu"]], [0.5])

    def test_host_lab_series(self):
        """The charts of one lab of the host Overview: a NetStudio lab, or containerlab labs."""
        lab = running_lab(self.host)
        self._node(lab, "leaf1", 2)
        self._node(None, "r1", 2, lab_name="by-hand")
        self._node(None, "r4", 2, lab_name="by-hand-r4")

        def names(key: str) -> list[str]:
            data = host_lab_series(self.host, key, "1h", self.now)
            return [node["name"] for node in data["nodes"]]

        self.assertEqual(names(f"lab:{lab.pk}"), ["leaf1"])
        self.assertEqual(names("clab:by-hand,by-hand-r4"), ["r1", "r4"])
        self.assertEqual(names("bogus"), [])

    def iso(self, delta: timedelta) -> str:
        """Return the time ``delta`` before now, ISO 8601."""
        return (self.now - delta).isoformat()

    def test_custom_window(self):
        """``from`` / ``to``: clamped to now and to the 7 days kept, step from the span."""
        window = get_window(
            {"from": self.iso(timedelta(hours=3)), "to": self.iso(timedelta(hours=1))}, self.now
        )
        self.assertEqual((window.key, window.step), ("custom", 300))
        self.assertEqual(window.end, self.now - timedelta(hours=1))
        window = get_window(
            {"from": self.iso(timedelta(days=30)), "to": self.iso(-timedelta(hours=5))}, self.now
        )
        self.assertEqual((window.end, window.step), (self.now, 1800))
        self.assertEqual(window.start, self.now - timedelta(days=7))
        short = get_window(
            {"from": self.iso(timedelta(minutes=40)), "to": self.iso(timedelta(0))}, self.now
        )
        self.assertEqual(short.step, 60)
        data = host_series(
            self.host,
            {"from": self.iso(timedelta(minutes=40)), "to": self.iso(timedelta(0))},
            self.now,
        )
        self.assertEqual(data["range"], "custom")
        self.assertEqual(data["to"], int(self.now.timestamp() * 1000))

    def test_custom_window_refused(self):
        cases = {
            "before its end": {
                "from": self.iso(timedelta(hours=1)),
                "to": self.iso(timedelta(hours=2)),
            },
            "at least 10 minutes": {
                "from": self.iso(timedelta(minutes=5)),
                "to": self.iso(timedelta(0)),
            },
            "needs a start and an end": {"from": self.iso(timedelta(hours=1))},
            "not a date": {"from": "yesterday", "to": self.iso(timedelta(0))},
        }
        for reason, params in cases.items():
            with self.subTest(reason), self.assertRaisesRegex(RangeError, reason):
                get_window(params, self.now)
        # Too old a period: nothing kept there, so too short once clamped.
        with self.assertRaisesRegex(RangeError, "7 days"):
            get_window(
                {"from": self.iso(timedelta(days=20)), "to": self.iso(timedelta(days=10))}, self.now
            )


class UsageTests(TestCase):
    """The last stats report of a host, by lab."""

    def setUp(self):
        self.host = make_host()
        enroll(self.host)
        self.lab = running_lab(self.host)

    def _report(self, when):
        rows = [
            ("dc-fabric", "leaf1", self.lab, 12.0, 512),
            ("dc-fabric", "leaf2", self.lab, None, 256),
            ("by-hand", "r1", None, 50.0, 1024),
        ]
        for lab_name, node, lab, cpu, memory in rows:
            NodeSample.objects.create(
                host=self.host,
                lab=lab,
                lab_name=lab_name,
                node_name=node,
                container_name=f"clab-{lab_name}-{node}",
                sampled_at=when,
                cpu_percent=cpu,
                memory_used_bytes=memory,
                memory_limit_bytes=2048,
            )

    def test_host_usage_by_lab(self):
        now = timezone.now()
        self._report(now - timedelta(minutes=10))  # older report: not shown
        self._report(now)
        report = host_usage(self.host)
        self.assertEqual(report.sampled_at, now)
        self.assertEqual(
            [(u.name, u.unmanaged) for u in report.labs], [("dc-fabric", False), ("by-hand", True)]
        )
        fabric = report.labs[0]
        self.assertEqual((fabric.cpu_percent, fabric.memory_used), (12.0, 768))
        self.assertEqual([n.memory_percent for n in fabric.nodes], [25, 12])
        self.assertEqual([u.name for u in lab_usage(self.lab).labs], ["dc-fabric"])

    def test_unmanaged_labs_grouped_then_managed(self):
        """Grouped hand-run labs are one row (Unmanaged tab rule), then the managed lab's name."""
        from apps.hosts.models import UnmanagedLab

        now = timezone.now()
        main = UnmanagedLab.objects.create(host=self.host, name="multivendor", seen_at=now)
        for name in ("multivendor-r4", "multivendor-r5"):
            UnmanagedLab.objects.create(host=self.host, name=name, grouped_in=main, seen_at=now)
        for lab_name, node in (
            ("multivendor", "r1"),
            ("multivendor-r4", "r4"),
            ("multivendor-r5", "r5"),
            ("scratch", "a"),
        ):
            NodeSample.objects.create(
                host=self.host,
                lab_name=lab_name,
                node_name=node,
                sampled_at=now,
                memory_used_bytes=100,
            )
        labs = host_usage(self.host).labs
        self.assertEqual([u.name for u in labs], ["multivendor", "scratch"])
        self.assertEqual([n.name for n in labs[0].nodes], ["r1", "r4", "r5"])
        self.assertEqual(labs[0].also, ["multivendor-r4", "multivendor-r5"])
        self.assertEqual(labs[0].memory_used, 300)

        UnmanagedLab.objects.filter(host=self.host, name__startswith="multivendor").update(
            managed_as=self.lab
        )
        labs = host_usage(self.host).labs
        hand_run = [u for u in labs if u.managed_as]
        self.assertEqual([(u.name, u.unmanaged) for u in hand_run], [(self.lab.name, True)])
        self.assertEqual(len(hand_run[0].nodes), 3)
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        page = self.client.get(reverse("hosts:detail", args=[self.host.pk]))
        self.assertContains(page, "Run by hand")
        self.assertContains(page, "multivendor, multivendor-r4, multivendor-r5")

    def test_stale_report_not_shown(self):
        self._report(timezone.now() - timedelta(minutes=5))
        self.assertIsNone(host_usage(self.host).sampled_at)
        self.assertEqual(lab_usage(self.lab).labs, [])

    def test_host_overview_tab(self):
        self._report(timezone.now())
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        url = reverse("hosts:detail", args=[self.host.pk])
        page = self.client.get(url)
        self.assertContains(page, "Resource history")
        self.assertContains(page, "apexcharts-3.54.1.min.js")
        self.assertContains(page, "Use by lab")
        self.assertContains(page, "Unmanaged")
        tab = self.client.get(url + "?tab=overview", HTTP_HX_TARGET="tab-content", **HTMX)
        self.assertContains(tab, reverse("metrics:host-series", args=[self.host.pk]))
        self.assertNotContains(tab, "<html")
        # The charts of each lab, as on the lab page, with the custom period.
        charts = reverse("metrics:host-lab-series", args=[self.host.pk])
        self.assertContains(tab, f"{charts}?lab=lab%3A{self.lab.pk}")
        self.assertContains(tab, f"{charts}?lab=clab%3Aby-hand")
        self.assertContains(tab, 'data-chart="lab-memory"', count=2)
        self.assertContains(tab, 'data-range="custom"', count=2)

    def test_lab_nodes_tab(self):
        self._report(timezone.now())
        self.client.force_login(self.lab.owner)
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(page, "Resource use")
        self.assertContains(page, 'data-chart="lab-cpu"')
        self.assertContains(page, 'data-chart="lab-memory"')
        self.assertContains(page, 'data-range="custom"')
        self.assertNotContains(page, "ns-node-usage")  # the charts replace the table
        # The node list comes first, the charts under it.
        html = page.content.decode()
        self.assertLess(html.index('class="p2-table lab-nodes-table"'), html.index("Resource use"))

    def test_lab_nodes_tab_without_sample(self):
        """No report of the lab yet: one line under the node list, no empty chart."""
        self.client.force_login(self.lab.owner)
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(page, "Resource use: no sample yet.")
        self.assertNotContains(page, 'data-chart="lab-cpu"')


class ViewTests(TestCase):
    """JSON series: administrators for a host, read access for a lab."""

    def setUp(self):
        self.host = make_host()
        enroll(self.host)
        self.lab = running_lab(self.host)

    def test_host_series_admin_only(self):
        url = reverse("metrics:host-series", args=[self.host.pk])
        self.client.force_login(make_user("someone", Role.LAB_USER))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        response = self.client.get(url + "?range=7d")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["range"], "7d")

    def test_lab_series_read_access(self):
        url = reverse("metrics:lab-series", args=[self.lab.pk])
        self.client.force_login(make_user("stranger", Role.LAB_USER))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.lab.owner)
        self.assertEqual(self.client.get(url).json()["step"], 60)

    def test_custom_range_refused_with_reason(self):
        """A custom range the charts cannot show answers 400 with the reason."""
        self.client.force_login(self.lab.owner)
        url = reverse("metrics:lab-series", args=[self.lab.pk])
        response = self.client.get(url, {"from": "2026-01-02T10:00Z", "to": "2026-01-02T09:00Z"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("before its end", response.json()["error"])

    def test_host_lab_series_admin_only(self):
        url = reverse("metrics:host-lab-series", args=[self.host.pk])
        self.client.force_login(make_user("someone", Role.LAB_USER))
        self.assertEqual(self.client.get(url, {"lab": f"lab:{self.lab.pk}"}).status_code, 403)
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        data = self.client.get(url, {"lab": f"lab:{self.lab.pk}", "range": "24h"}).json()
        self.assertEqual((data["range"], data["charts"]["lab-cpu"]["series"]), ("24h", []))
