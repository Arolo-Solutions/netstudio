"""The summary next to a studio validation: ``topology.summary``.

The studio used to compute these in JavaScript (``panel.js`` ``blocksStart``, ``checkVerdict``;
``model.js`` ``counts``, ``memoryEstimate``, ``pendingForwards``). The server sends them with
every validation (``POST validate``, the save, the first one of the page); these tests are the
Python side of the JavaScript tests removed with those functions.
"""

import json

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.hosts.models import HostImage
from apps.labs.models import Lab, LabShare, PortForward
from apps.labs.services.studio import studio_config
from apps.labs.services.topology import parse_payload, save_topology, validate
from apps.labs.services.topology.summary import can_start, summary, verdict
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import (
    link,
    load_images,
    make_templates,
    node,
    payload,
    two_routers,
)


def _routers_and_app() -> dict:
    """Two linked routers and an app, all new: 4096 + 4096 + 512 MB."""
    return payload(
        [node("new-1", "r1"), node("new-2", "r2"), node("new-3", "app1", "linux")],
        [link("new-4", "new-1", "e1-1", "new-2", "e1-1")],
    )


class VerdictTests(TestCase):
    """What the validation box says about a start (was ``checkVerdict``)."""

    def test_warnings_that_can_refuse_the_start(self) -> None:
        """Never "can be started" next to a warning that says the start is refused."""
        one = verdict(0, 2, 1, True)
        self.assertEqual((one["kind"], one["check"]), ("warning", "blocking"))
        self.assertEqual(one["title"], "The start can be refused")
        self.assertIn("A warning below says", one["text"])
        two = verdict(0, 2, 2, False)
        self.assertEqual(two["title"], "No error")
        self.assertIn("2 warnings below say", two["text"])

    def test_warnings_that_do_not_block(self) -> None:
        """Warnings only: the lab can be started, or nothing promised without the right."""
        self.assertEqual(verdict(0, 3, 0, True)["title"], "The lab can be started")
        self.assertEqual(verdict(0, 3, 0, True)["check"], "warnings")
        self.assertEqual(verdict(0, 3, 0, False)["title"], "No error")

    def test_errors_and_valid(self) -> None:
        """Errors win over every warning; nothing at all is valid."""
        errors = verdict(2, 1, 1, True)
        self.assertEqual((errors["kind"], errors["check"]), ("danger", "errors"))
        self.assertEqual(errors["title"], "2 errors to fix before starting")
        self.assertEqual(verdict(1, 0, 0, False)["title"], "1 error")
        valid = verdict(0, 0, 0, True)
        self.assertEqual((valid["kind"], valid["check"]), ("success", "valid"))
        self.assertEqual(valid["text"], "The lab can be started.")
        self.assertEqual(verdict(0, 0, 0, False)["text"], "No error, no warning.")


class SummaryTests(TestCase):
    """Counts, memory, pending forwards and the start verdict of a payload."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates, a draft lab on a host with every library image."""
        make_templates()
        cls.user = make_user("ana")
        cls.host = make_host()
        load_images(cls.host)
        cls.lab = make_lab(cls.user, cls.host, name="lab1")

    def summary_of(self, data: dict, **options) -> dict:
        """The summary of the validation of ``data``."""
        topology = parse_payload(data)
        result = validate(self.lab, topology)
        return summary(
            self.lab, topology, result, startable=options.pop("startable", True), **options
        )

    def test_counts_per_category_and_links(self) -> None:
        """Nodes per template category and the links (was ``model.counts``)."""
        self.assertEqual(
            self.summary_of(_routers_and_app())["counts"],
            {"router": 2, "firewall": 0, "app": 1, "links": 1},
        )

    def test_memory_against_the_free_memory_of_the_host(self) -> None:
        """The memory of every node in MB (was ``model.memoryEstimate``), and its share of the
        free memory of the host once reported."""
        memory = self.summary_of(_routers_and_app())["memory"]
        self.assertEqual(memory, {"estimate_mb": 8704, "free_mb": None, "percent": None})
        self.host.facts = {"memory_free_bytes": 16 * 1024**3}
        self.host.save(update_fields=["facts"])
        self.lab.refresh_from_db()
        memory = self.summary_of(_routers_and_app())["memory"]
        self.assertEqual(memory, {"estimate_mb": 8704, "free_mb": 16384, "percent": 53})
        self.host.facts = {"memory_free_bytes": 4 * 1024**3}
        self.host.save(update_fields=["facts"])
        self.lab.refresh_from_db()
        self.assertEqual(self.summary_of(_routers_and_app())["memory"]["percent"], 100)

    def test_pending_forwards(self) -> None:
        """The rules waiting for the next deployment (was ``model.pendingForwards``)."""
        save_topology(self.lab, parse_payload(two_routers()), self.user, 0)
        self.assertEqual(self.summary_of(two_routers())["pending_forwards"], 0)
        spine = self.lab.nodes.get(name="spine1")
        for port, status in ((22, "pending_add"), (80, "pending_remove"), (443, "deployed")):
            PortForward.objects.create(
                lab=self.lab,
                node=spine,
                host=self.host,
                node_port=port,
                protocol="tcp",
                host_port=20000 + port,
                status=status,
            )
        self.assertEqual(self.summary_of(two_routers())["pending_forwards"], 2)

    def test_counts_and_verdict(self) -> None:
        """Errors, warnings and the warnings that can refuse the start (``blocks_start``)."""
        data = two_routers()
        data["nodes"][1]["name"] = "spine1"
        out = self.summary_of(data)
        self.assertEqual((out["errors"], out["blocking"]), (2, 0))
        self.assertEqual(out["verdict"]["check"], "errors")
        HostImage.objects.filter(host=self.host).update(present=False)
        out = self.summary_of(two_routers())
        self.assertEqual((out["errors"], out["blocking"]), (0, 2))
        self.assertEqual(out["verdict"]["check"], "blocking")
        self.assertEqual(
            self.summary_of(two_routers(), startable=False)["verdict"]["title"], "No error"
        )

    def test_unreadable_text_counts_as_an_error(self) -> None:
        """A field typed as text that cannot be read makes the verdict an error one."""
        data = two_routers()
        data["nodes"][0]["cpu"] = "abc"
        out = self.summary_of(data)
        self.assertEqual(out["errors"], 1)
        self.assertEqual(out["verdict"]["title"], "1 error to fix before starting")

    def test_blocks_start_per_issue(self) -> None:
        """Every error blocks the start; a warning only when the start cannot send its image."""
        HostImage.objects.filter(host=self.host).update(present=False)
        data = two_routers()
        data["nodes"].append(node("new-9", "spine1"))
        answer = validate(self.lab, parse_payload(data)).as_dict()
        self.assertTrue(answer["errors"])
        self.assertTrue(all(issue["blocks_start"] for issue in answer["errors"]))
        by_code = {issue["code"]: issue["blocks_start"] for issue in answer["warnings"]}
        self.assertTrue(by_code["image_not_sendable"])
        self.assertFalse(by_code["node_without_links"])

    def test_can_start(self) -> None:
        """A user with write access, on a draft, stopped or failed lab."""
        for state, startable in (("draft", True), ("stopped", True), ("failed", True)):
            self.assertEqual(can_start(Lab(state=state), True), startable, state)
        for state in ("running", "deploying", "paused"):
            self.assertFalse(can_start(Lab(state=state), True), state)
        self.assertFalse(can_start(Lab(state="draft"), False))


class SummaryAnswerTests(TestCase):
    """The summary in the answers the studio reads: validate, save, the page's config."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates, a draft lab of ``ana``, shared read-only with ``bob``."""
        make_templates()
        cls.user = make_user("ana")
        cls.reader = make_user("bob", Role.LAB_USER)
        host = make_host()
        load_images(host)
        cls.lab = make_lab(cls.user, host, name="lab1")
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access="read")

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.user)

    def post(self, name: str, data: dict, query: str = "", method: str = "post"):
        """Send ``data`` as JSON to ``labs:<name>``."""
        url = reverse(f"labs:{name}", args=[self.lab.pk]) + query
        call = getattr(self.client, method)
        return call(url, json.dumps(data), content_type="application/json")

    def test_validate_answers_the_summary(self) -> None:
        """``POST validate``: the summary, a field typed as text that cannot be read counted."""
        body = self.post("validate", two_routers()).json()
        self.assertEqual(set(body), {"errors", "warnings", "summary"})
        self.assertEqual(body["summary"]["counts"]["router"], 2)
        self.assertEqual(body["summary"]["verdict"]["check"], "valid")
        data = two_routers()
        data["nodes"][0]["env"] = "A=1\nnoequals"
        data["links"][0]["mtu"] = "big"
        body = self.post("validate", data).json()
        self.assertEqual(body["summary"]["errors"], 2)
        self.assertEqual(
            {(issue["field"], issue["code"]) for issue in body["errors"]},
            {("env", "invalid_env_line"), ("mtu", "not_a_number")},
        )

    def test_save_answers_the_summary_of_the_stored_topology(self) -> None:
        """``PUT topology``: the summary of what is stored now."""
        data = two_routers()
        data["expected_version"] = 0
        body = self.post("topology", data, method="put").json()
        self.assertEqual(
            body["summary"]["counts"], {"router": 2, "firewall": 0, "app": 0, "links": 1}
        )
        self.assertEqual(body["summary"]["pending_forwards"], 0)
        self.assertEqual(body["summary"]["memory"]["estimate_mb"], 8192)

    def test_page_config_carries_the_first_summary(self) -> None:
        """The page shows the summary of the stored topology before its first validation; a
        reader is promised no start."""
        save_topology(self.lab, parse_payload(two_routers()), self.user, 0)
        config = studio_config(self.lab, True, self.user)
        self.assertEqual(config["validation"]["summary"]["counts"]["links"], 1)
        self.assertEqual(
            config["validation"]["summary"]["verdict"]["text"], "The lab can be started."
        )
        reader = studio_config(self.lab, False, self.reader)
        self.assertEqual(
            reader["validation"]["summary"]["verdict"]["text"], "No error, no warning."
        )

    def test_rest_validate_of_a_reader(self) -> None:
        """The stored topology validated with read access: no start promised."""
        from apps.labs.services.topology_crud import TopologyCrud

        save_topology(self.lab, parse_payload(two_routers()), self.user, 0)
        answer = TopologyCrud(self.reader).validate(self.lab.pk)
        self.assertEqual(answer["summary"]["verdict"]["title"], "The topology is valid")
        self.assertEqual(answer["summary"]["verdict"]["text"], "No error, no warning.")
        owner = TopologyCrud(self.user).validate(self.lab.pk)
        self.assertEqual(owner["summary"]["verdict"]["text"], "The lab can be started.")
