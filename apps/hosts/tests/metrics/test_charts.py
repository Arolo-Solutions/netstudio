"""The charts the server sends ready to draw (once the KINDS, headroom and empty texts of
usage-charts.js)."""

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.hosts.metrics.services.charts import (
    NO_DATA,
    NO_DATA_RANGE,
    headroom,
    host_charts,
    lab_charts,
)
from apps.hosts.tests.metrics.helpers import enroll, make_host, make_user, running_lab


def points(*values):
    """``[[ms, value], ...]`` one minute apart."""
    return [[i * 60000, value] for i, value in enumerate(values)]


class ChartTests(SimpleTestCase):
    """Which lines each chart draws, its maximum and format, and the text of an empty chart."""

    def test_lab_stacks_its_nodes_then_the_limit_at_its_level(self) -> None:
        """One part per node, then the limit: the band from the total up to the limit."""
        data = {
            "range": "1h",
            "cpu": points(30, 40),
            "memory": points(300, 400),
            "memory_limit": points(1000, 1000),
            "nodes": [
                {"name": "leaf1", "cpu": points(10, 20), "memory": points(100, 200)},
                {"name": "leaf2", "cpu": points(20, 20), "memory": points(200, 200)},
            ],
        }
        charts = lab_charts(data)
        memory = charts["lab-memory"]
        self.assertEqual(
            [(s["name"], s["role"]) for s in memory["series"]],
            [("leaf1", "part"), ("leaf2", "part"), ("Memory limit", "limit")],
        )
        self.assertEqual(memory["series"][2]["data"], points(700, 600))
        self.assertEqual(memory["series"][2]["limit"], points(1000, 1000))
        self.assertEqual(
            (memory["stacked"], memory["format"], memory["max"]), (True, "bytes", None)
        )
        self.assertEqual(memory["total"], points(300, 400))
        cpu = charts["lab-cpu"]
        self.assertEqual([s["name"] for s in cpu["series"]], ["leaf1", "leaf2"])
        self.assertEqual((cpu["format"], cpu["total"]), ("percent", points(30, 40)))
        self.assertEqual(cpu["empty_message"], "")

    def test_headroom_breaks_where_a_value_is_missing(self) -> None:
        """No band where the limit or the total is unknown; never below 0."""
        self.assertEqual(
            headroom(points(1000, None, 100), points(300, 300, 200)), points(700, None, 0)
        )
        self.assertEqual(headroom(points(1000), None), points(None))

    def test_host_machine_then_labs_empty_lines_left_out(self) -> None:
        """The machine is the total, a lab without a point is left out; CPU up to 100 %,
        memory and disk up to the machine."""
        data = {
            "range": "1h",
            "cpu": points(12, 14),
            "memory": points(5, 6),
            "disk": points(5, 5),
            "memory_total": 1000,
            "disk_total": None,
            "labs": [
                {"name": "dc-fabric", "cpu": points(2, 3), "memory": points(1, 1)},
                {"name": "idle", "cpu": points(None, None), "memory": points(None, None)},
            ],
        }
        charts = host_charts(data)
        cpu = charts["cpu"]
        self.assertEqual(
            [(s["name"], s["role"]) for s in cpu["series"]],
            [("Machine", "total"), ("dc-fabric", "part")],
        )
        self.assertEqual((cpu["max"], cpu["format"], cpu["stacked"]), (100, "percent", False))
        self.assertEqual(charts["memory"]["max"], 1000)
        self.assertEqual(
            [(s["name"], s["role"]) for s in charts["disk"]["series"]], [("Disk used", "single")]
        )
        self.assertIsNone(charts["disk"]["max"])

    def test_empty_texts(self) -> None:
        """No point: the text of a fixed range, or of a custom one."""
        for key, text in (("1h", NO_DATA), ("custom", NO_DATA_RANGE)):
            charts = lab_charts({"range": key, "cpu": [], "memory": [], "nodes": []})
            self.assertEqual(charts["lab-cpu"]["series"], [])
            self.assertEqual(charts["lab-cpu"]["empty_message"], text)
            self.assertEqual(charts["lab-memory"]["empty_message"], text)


class ChartViewTests(TestCase):
    """The views answer the period and the charts, and refuse a custom period with its reason."""

    def setUp(self) -> None:
        """A running lab of an enrolled host, its owner signed in."""
        self.host = make_host()
        enroll(self.host)
        self.lab = running_lab(self.host)
        self.client.force_login(self.lab.owner)

    def test_lab_answer(self) -> None:
        """``{range, step, from, to, charts}``, the raw series left out."""
        data = self.client.get(reverse("metrics:lab-series", args=[self.lab.pk])).json()
        self.assertEqual(sorted(data), ["charts", "from", "range", "step", "to"])
        self.assertEqual(sorted(data["charts"]), ["lab-cpu", "lab-memory"])
        self.assertEqual(data["charts"]["lab-cpu"]["empty_message"], NO_DATA)

    def test_host_answer(self) -> None:
        """The host Overview gets its three charts."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        data = self.client.get(reverse("metrics:host-series", args=[self.host.pk])).json()
        self.assertEqual(sorted(data["charts"]), ["cpu", "disk", "memory"])

    def test_custom_period_checked_by_the_server(self) -> None:
        """Custom with a start or end that is not a date (sent empty by the page): 400 with
        the reason the page shows."""
        url = reverse("metrics:lab-series", args=[self.lab.pk])
        for query in ({"range": "custom", "from": "", "to": ""}, {"range": "custom"}):
            response = self.client.get(url, query)
            self.assertEqual(response.status_code, 400, query)
            self.assertEqual(response.json()["error"], "A custom range needs a start and an end.")
