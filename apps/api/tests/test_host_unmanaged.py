"""Labs started by hand in REST and MCP, on the service of the Manage dialog: list, read,
proposal, manage (and Manage and restart, which needs the lab named again)."""

from unittest import mock

from django.test import TestCase

from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.tests.images.factories import make_image
from apps.hosts.models import UnmanagedLab
from apps.hosts.tests import test_manage
from apps.hosts.tests.test_manage import fake_diff_ids, recorded_result, run_read
from apps.labs.models import Lab
from apps.operations.models import Job, Operation

ADDRESSES = {"r1-srl": "172.22.0.20", "r2-ceos": "172.22.0.21", "r4-xe": ""}


@mock.patch("apps.hosts.services.manage.diff_ids", fake_diff_ids)
@mock.patch("apps.daemonapi.services.host_images.diff_ids", fake_diff_ids)
class UnmanagedApiTests(TestCase):
    """``/hosts/<id>/unmanaged`` and the Manage tools."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The host of the Manage page tests, with multivendor and multivendor-r4."""
        test_manage.ManageTests.setUpTestData.__func__(cls)
        cls.base = f"hosts/{cls.host.pk}/unmanaged"

    def setUp(self) -> None:
        """A write token for each role, a read token of the lab user."""
        self.tokens = {
            "admin": make_token(self.admin),
            "lab_user": make_token(self.lab_user),
            "viewer": make_token(self.viewer),
            "reader": make_token(self.lab_user, "read", name="read"),
        }

    def api(self, who: str = "lab_user") -> ApiClient:
        """Return an API client with the token of ``who``."""
        return ApiClient(self.tokens[who])

    def read(self) -> int:
        """Queue the read as the lab user and answer it; return the operation id."""
        response = self.api().post(f"{self.base}/multivendor/read")
        self.assertEqual(response.status_code, 202, response.content)
        operation_id = response.json()["operation"]["id"]
        run_read(Operation.objects.get(pk=operation_id), recorded_result())
        return operation_id

    def test_list(self) -> None:
        """Administrators get the groups, as the Unmanaged tab; others are refused."""
        response = self.api("admin").get(self.base)
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()["results"]
        self.assertEqual([row["name"] for row in rows], ["multivendor"])
        self.assertEqual(rows[0]["grouped"], ["multivendor-r4"])
        self.assertEqual(self.api().get(self.base).status_code, 403)
        tool = McpClient(self.tokens["admin"]).tool("list_host_unmanaged", host_id=self.host.pk)
        self.assertEqual(tool["structuredContent"], response.json())

    def test_read_and_proposal(self) -> None:
        """A viewer and a read token cannot read; the proposal waits for the daemon."""
        self.assertEqual(self.api("viewer").post(f"{self.base}/multivendor/read").status_code, 403)
        self.assertEqual(self.api("reader").post(f"{self.base}/multivendor/read").status_code, 403)
        pending = self.api().post(f"{self.base}/multivendor/read").json()["operation"]["id"]
        path = f"{self.base}/multivendor/proposal"
        waiting = self.api().get(path, operation=pending)
        self.assertEqual(waiting.status_code, 409)
        self.assertEqual(waiting.json()["error"]["code"], "pending")
        run_read(Operation.objects.get(pk=pending), recorded_result())
        response = self.api().get(path, operation=pending)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["subnet"], "172.22.0.0/24")
        self.assertEqual(
            sorted(node["name"] for node in data["nodes"]), ["r1-srl", "r2-ceos", "r4-xe"]
        )
        self.assertEqual(len(data["destroy_commands"]), 2)
        tool = McpClient(self.tokens["lab_user"]).tool(
            "get_unmanaged_proposal", host_id=self.host.pk, name="multivendor", operation=pending
        )
        self.assertEqual(tool["structuredContent"], data)
        self.assertEqual(self.api().get(f"{self.base}/nope/proposal", operation=1).status_code, 404)

    def test_manage(self) -> None:
        """The lab is created as the dialog does; a second Manage is refused."""
        test_manage.ManageTests.make_c8000v(self)
        operation = self.read()
        path = f"{self.base}/multivendor/manage"
        body = {"operation": operation, "lab_name": "multivendor", "subnet": "172.22.0.0/24"}
        bad = self.api().post(path, {**body, "lab_name": "Bad Name", "addresses": ADDRESSES})
        self.assertEqual(bad.status_code, 422, bad.content)
        self.assertIn("name", bad.json()["error"]["details"]["fields"])
        response = self.api().post(path, {**body, "addresses": ADDRESSES})
        self.assertEqual(response.status_code, 201, response.content)
        lab = Lab.objects.get(name="multivendor", host=self.host)
        self.assertEqual(response.json()["lab"]["id"], lab.pk)
        self.assertIsNone(response.json()["destroy"])
        self.assertEqual(UnmanagedLab.objects.filter(managed_as=lab).count(), 2)
        again = McpClient(self.tokens["lab_user"]).tool(
            "manage_unmanaged_lab",
            host_id=self.host.pk,
            name="multivendor",
            operation=operation,
            lab_name="other",
            subnet="172.22.0.0/24",
        )
        self.assertEqual(again["structuredContent"]["error"]["code"], "managed")

    def test_restart_needs_the_lab_named(self) -> None:
        """Manage and restart without the name of the lab started by hand creates nothing;
        with it, the stop is queued."""
        test_manage.ManageTests.make_c8000v(self)
        make_image("vrnetlab/cisco_c8000v", "17.15.01a", image_id="sha256:c8000v")
        operation = self.read()
        client = McpClient(self.tokens["lab_user"])
        args = {
            "host_id": self.host.pk,
            "name": "multivendor",
            "operation": operation,
            "lab_name": "multivendor",
            "subnet": "172.22.0.0/24",
            "addresses": ADDRESSES,
            "restart": True,
        }
        for confirm in ("", "yes", "multivendor-r4"):
            refused = client.tool("manage_unmanaged_lab", **args, confirm_destroy=confirm)
            error = refused["structuredContent"]["error"]
            self.assertEqual(error["code"], "invalid", confirm)
            self.assertIn("confirm_destroy", error["details"]["fields"])
        self.assertFalse(Lab.objects.filter(host=self.host).exists())
        result = client.tool("manage_unmanaged_lab", **args, confirm_destroy="multivendor")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["destroy"]["kind"], "unmanaged_destroy")
        self.assertTrue(Job.objects.filter(type=Job.Type.LAB_DESTROY_UNMANAGED).exists())
