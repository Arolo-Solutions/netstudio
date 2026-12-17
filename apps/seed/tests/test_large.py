"""Tests of ``seed_demo --large`` and ``measure_pages``."""

from io import StringIO

from django.core.management import CommandError, call_command
from django.db import models
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.core.edition import Edition
from apps.hosts.models import Host
from apps.labs.models import Lab, Link, Node
from apps.operations.models import Operation
from apps.seed.services.demo import seed_demo
from apps.seed.services.measure import HOST_PAGES, LAB_PAGES, LIST_PAGES, measure_pages


def seed(*args: str) -> str:
    """Run ``seed_demo`` with DEBUG on and return its output."""
    out = StringIO()
    with override_settings(DEBUG=True):
        call_command("seed_demo", *args, stdout=out)
    return out.getvalue()


@override_settings(EDITION=Edition(max_hosts=None))
class SeedLargeTests(TestCase):
    """``--large`` reaches the volume of the performance budget, once."""

    @classmethod
    def setUpTestData(cls):
        """Seed the large data set once."""
        cls.output = seed("--large")

    def test_volume(self):
        """20 labs, at least 200 nodes, 5 hosts."""
        self.assertEqual(Host.objects.count(), 5)
        self.assertEqual(Lab.objects.count(), 20)
        self.assertEqual(Node.objects.count(), 206)
        self.assertEqual(Link.objects.count(), 258)
        self.assertIn("labs: 20", self.output)

    def test_generated_labs(self):
        """The 13 generated labs are on lab-host-5, 12 nodes each, in several states."""
        labs = Lab.objects.filter(name__startswith="scale-")
        self.assertEqual(labs.count(), 13)
        self.assertEqual(set(labs.values_list("host__name", flat=True)), {"lab-host-5"})
        for lab in labs:
            self.assertEqual(lab.nodes.count(), 12)
            self.assertEqual(lab.links.count(), 16)
        states = set(labs.values_list("state", flat=True))
        self.assertTrue({"draft", "running", "stopped", "paused", "degraded"} <= states)
        running = labs.filter(state=Lab.State.RUNNING).first()
        self.assertTrue(running.mgmt_subnet.startswith("172.24."))

    def test_operation_history(self):
        """100 finished operations per lab, dated back from 21 Oct, some failed."""
        history = Operation.objects.filter(options={"seed": "history"})
        self.assertEqual(history.count(), 2000)
        self.assertTrue(history.filter(status=Operation.Status.FAILED).exists())
        self.assertFalse(history.exclude(created_at=models.F("started_at")).exists())

    def test_idempotent(self):
        """A second run adds nothing."""
        seed("--large")
        self.assertEqual(Operation.objects.filter(options={"seed": "history"}).count(), 2000)
        self.assertEqual(Lab.objects.count(), 20)
        self.assertEqual(Node.objects.count(), 206)
        self.assertEqual(Host.objects.count(), 5)

    def test_default_run_has_no_large_data(self):
        """Without ``--large`` nothing of the large data set is added (fresh database)."""
        Lab.objects.filter(name__startswith="scale-").delete()
        Host.objects.filter(name="lab-host-5").delete()
        seed()
        self.assertFalse(Host.objects.filter(name="lab-host-5").exists())
        self.assertEqual(Lab.objects.count(), 7)


@override_settings(EDITION=Edition(max_hosts=1))
class SeedLargeOneHostTests(TestCase):
    """``--large`` in Core."""

    def test_every_lab_on_the_only_host(self):
        """Same labs and nodes, all on lab-host-1; a second run adds nothing."""
        for _run in range(2):
            seed("--large")
            self.assertEqual(Host.objects.get().name, "lab-host-1")
            self.assertEqual(Lab.objects.count(), 20)
            self.assertEqual(Node.objects.count(), 206)


class MeasurePagesTests(TestCase):
    """``measure_pages`` measures every page and fails over the budget."""

    @classmethod
    def setUpTestData(cls):
        """The base demo data, without the large set."""
        with override_settings(DEBUG=True):
            seed_demo()

    def test_every_page_measured(self):
        """One line per list page and per lab page, every lab counted."""
        out = StringIO()
        call_command("measure_pages", "--runs", "1", "--budget", "100000", stdout=out)
        text = out.getvalue()
        for page, *_rest in LIST_PAGES + HOST_PAGES + LAB_PAGES:
            self.assertIn(page, text)
        self.assertIn("All pages under 100000 ms", text)

    def test_over_budget_fails(self):
        """A budget no page can meet makes the command fail."""
        with self.assertRaisesMessage(CommandError, "Over the 0 ms budget"):
            call_command("measure_pages", "--runs", "1", "--budget", "0", stdout=StringIO())

    def test_unknown_user(self):
        """The user to sign in as must exist."""
        with self.assertRaisesMessage(CommandError, "nobody"):
            call_command("measure_pages", "--user", "nobody", stdout=StringIO())

    def test_queries_do_not_grow_with_labs(self):
        """The list and map pages run as many queries with 20 labs as with 7 (no N+1)."""
        user = User.objects.get(username="alice")
        before = {result.page: result.queries for result in measure_pages(user, runs=1)}
        with override_settings(DEBUG=True):
            seed_demo(large=True)
        user = User.objects.get(username="alice")  # the seed set the password again
        after = {result.page: result.queries for result in measure_pages(user, runs=1)}
        self.assertEqual(after, before)
