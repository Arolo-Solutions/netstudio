"""Host administration in REST and MCP, on the services of the host pages: register a host,
change its settings, issue an enrollment token, revoke the daemon, delete the host."""

from django.test import override_settings

from apps.api.tests.fixtures import ApiFixture
from apps.core.edition import Edition
from apps.hosts.models import Host
from apps.hosts.services import hash_secret
from apps.labs.models import PortForward


@override_settings(EDITION=Edition(max_hosts=None))
class HostCreateTests(ApiFixture):
    """``POST /hosts`` and ``add_host``."""

    def test_rest_create(self) -> None:
        """An administrator registers a pending host with the defaults of the Add host dialog;
        the answer holds the token once, the next reads never do."""
        response = self.api("root").post("hosts", {"name": "Lab-Host-2", "address": "10.0.0.9"})
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        host = Host.objects.get(name="lab-host-2")
        self.assertEqual(data["host"]["id"], host.pk)
        self.assertEqual(data["host"]["status"], "pending")
        self.assertEqual((host.port_range, host.mgmt_pool), ("20000-29999", "172.20.0.0/16"))
        token = data["enrollment"]["token"]
        self.assertTrue(token.startswith("nse_"))
        self.assertIn(token, data["enrollment"]["install_command"])
        self.assertFalse(data["enrollment"]["reinstall"])
        self.assertTrue(host.enrollment_tokens.filter(token_hash=hash_secret(token)).exists())
        self.assertIsNotNone(data["host"]["daemon"]["enrollment_token_expires_at"])
        for read in (
            self.api("root").get(f"hosts/{host.pk}"),
            self.api("root").get("hosts"),
            self.api().get("hosts"),
        ):
            self.assertNotIn(token, read.content.decode())
        listed = self.mcp("root").tool("list_hosts")
        self.assertNotIn(token, str(listed))

    def test_rest_create_refused(self) -> None:
        """A lab user and a read token are refused; nothing is created."""
        body = {"name": "lab-host-2", "address": "10.0.0.9"}
        refused = self.api().post("hosts", body)
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["error"]["code"], "admin_only")
        self.assertEqual(self.api("reader").post("hosts", body).status_code, 403)
        self.assertFalse(Host.objects.filter(name="lab-host-2").exists())

    def test_rest_create_invalid(self) -> None:
        """The form of the dialog refuses a bad address and a bad range, per field (422)."""
        response = self.api("root").post(
            "hosts", {"name": "lab-host-2", "address": "not an address", "port_range": "9-1"}
        )
        self.assertEqual(response.status_code, 422, response.content)
        fields = response.json()["error"]["details"]["fields"]
        self.assertIn("address", fields)
        self.assertIn("port_range", fields)
        taken = self.api("root").post("hosts", {"name": self.host.name, "address": "10.0.0.9"})
        self.assertIn("name", taken.json()["error"]["details"]["fields"])
        unknown = self.api("root").post("hosts", {"name": "x", "address": "a", "status": "online"})
        self.assertEqual(unknown.status_code, 400)
        removed = self.api("root").post("hosts", {"name": "x", "address": "a", "max_labs": 4})
        self.assertEqual(removed.status_code, 400)
        self.assertIn("Unknown settings: max_labs", removed.json()["error"]["message"])
        typed = self.api("root").post("hosts", {"name": "x", "address": "a", "note": True})
        self.assertEqual(typed.status_code, 400)
        self.assertEqual(Host.objects.count(), 1)

    def test_mcp_create(self) -> None:
        """add_host answers as REST; a lab user and a read token are refused."""
        result = self.mcp("root").tool("add_host", name="lab-host-3", address="lh3.example.net")
        self.assertFalse(result["isError"], result)
        self.assertIn("token", result["structuredContent"]["enrollment"])
        settings = result["structuredContent"]["host"]["settings"]
        self.assertEqual(settings["address"], "lh3.example.net")
        refused = self.mcp().tool("add_host", name="lab-host-4", address="10.0.0.4")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "admin_only")
        read = self.mcp("reader").tool("add_host", name="lab-host-4", address="10.0.0.4")
        self.assertEqual(read["structuredContent"]["error"]["code"], "read_only_token")
        bad = self.mcp("root").tool("add_host", name="lab-host-4", address="-bad-")
        self.assertEqual(bad["structuredContent"]["error"]["code"], "invalid")
        self.assertFalse(Host.objects.filter(name="lab-host-4").exists())

    @override_settings(EDITION=Edition(max_hosts=1))
    def test_limit_of_the_edition(self) -> None:
        """A host over the limit of the edition: 409 over REST, refused over MCP."""
        data = {"name": "lab-host-3", "address": "lh3.example.net"}
        response = self.api("root").post("hosts", data)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "edition_limit")
        result = self.mcp("root").tool("add_host", **data)
        self.assertEqual(result["structuredContent"]["error"]["code"], "edition_limit")
        self.assertEqual(Host.objects.count(), 1)


class HostSettingsTests(ApiFixture):
    """``PATCH /hosts/<id>`` and ``set_host``."""

    def test_rest_update(self) -> None:
        """Only the settings given change; the detail carries them back."""
        path = f"hosts/{self.host.pk}"
        before = self.api("root").get(path).json()["settings"]
        response = self.api("root").patch(path, {"description": "rack 4"})
        self.assertEqual(response.status_code, 200, response.content)
        settings = response.json()["settings"]
        self.assertEqual(settings["description"], "rack 4")
        self.assertEqual(settings["address"], before["address"])
        self.assertEqual(settings["port_range"], before["port_range"])
        self.assertNotIn("max_labs", settings)
        removed = self.api("root").patch(path, {"max_labs": None})
        self.assertEqual(removed.status_code, 400)
        self.assertIn("Unknown settings: max_labs", removed.json()["error"]["message"])

    def test_rest_update_refused(self) -> None:
        """A lab user, a read token, an empty body; a range that drops a used port (422)."""
        path = f"hosts/{self.host.pk}"
        self.assertEqual(self.api().patch(path, {"note": "x"}).status_code, 403)
        self.assertEqual(self.api("reader").patch(path, {"note": "x"}).status_code, 403)
        self.assertEqual(self.api("root").patch(path, {}).status_code, 400)
        node = self.lab.nodes.first()
        PortForward.objects.create(
            lab=self.lab, node=node, host=self.host, host_port=25000, node_port=22
        )
        response = self.api("root").patch(path, {"port_range": "20000-24000"})
        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("port_range", response.json()["error"]["details"]["fields"])
        self.host.refresh_from_db()
        self.assertEqual(self.host.port_range, "20000-29999")
        self.assertEqual(self.api("root").patch("hosts/999999", {"note": "x"}).status_code, 404)

    def test_mcp_update(self) -> None:
        """set_host answers what PATCH answers."""
        result = self.mcp("root").tool("set_host", host_id=self.host.pk, note="via MCP")
        self.assertFalse(result["isError"], result)
        self.assertEqual(
            result["structuredContent"], self.api("root").get(f"hosts/{self.host.pk}").json()
        )
        refused = self.mcp().tool("set_host", host_id=self.host.pk, note="x")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "admin_only")


@override_settings(EDITION=Edition(max_hosts=None))
class HostTokenRevokeDeleteTests(ApiFixture):
    """``POST /hosts/<id>/enrollment-token``, ``/revoke``, ``DELETE /hosts/<id>`` and their
    tools."""

    def test_token(self) -> None:
        """A reinstall token on an online host, with its commands; the previous one stops."""
        path = f"hosts/{self.host.pk}/enrollment-token"
        self.assertEqual(self.api().post(path).status_code, 403)
        self.assertEqual(self.api("reader").post(path).status_code, 403)
        first = self.api("root").post(path)
        self.assertEqual(first.status_code, 201, first.content)
        enrollment = first.json()["enrollment"]
        self.assertTrue(enrollment["reinstall"])
        self.assertIn("--upgrade", enrollment["update_command"])
        second = self.mcp("root").tool("add_host_token", host_id=self.host.pk)
        self.assertFalse(second["isError"], second)
        token = second["structuredContent"]["enrollment"]["token"]
        self.assertNotEqual(token, enrollment["token"])
        active = self.host.enrollment_tokens.filter(used_at=None, revoked_at=None)
        self.assertEqual(list(active.values_list("token_hash", flat=True)), [hash_secret(token)])
        self.assertNotIn(token, self.api("root").get(f"hosts/{self.host.pk}").content.decode())
        self.assertEqual(self.api("root").post("hosts/999999/enrollment-token").status_code, 404)

    def test_revoke(self) -> None:
        """The daemon goes offline; a second revoke is refused: nothing is active."""
        path = f"hosts/{self.host.pk}/revoke"
        self.assertEqual(self.api().post(path).status_code, 403)
        self.assertEqual(self.api("reader").post(path).status_code, 403)
        response = self.api("root").post(path)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["status"], "offline")
        self.assertFalse(response.json()["daemon"]["enrolled"])
        again = self.mcp("root").tool("revoke_host_daemon", host_id=self.host.pk)
        self.assertEqual(again["structuredContent"]["error"]["code"], "refused")

    def test_delete(self) -> None:
        """Refused while a lab is on the host; an empty host is deleted."""
        path = f"hosts/{self.host.pk}"
        self.assertEqual(self.api().delete(path).status_code, 403)
        self.assertEqual(self.api("reader").delete(path).status_code, 403)
        in_use = self.api("root").delete(path)
        self.assertEqual(in_use.status_code, 409)
        self.assertEqual(in_use.json()["error"]["code"], "in_use")
        self.assertIn(self.lab.name, in_use.json()["error"]["message"])
        spare = self.api("root").post("hosts", {"name": "spare", "address": "10.0.0.8"}).json()
        result = self.mcp("root").tool("delete_host", host_id=spare["host"]["id"])
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"], {"deleted": "spare"})
        self.assertFalse(Host.objects.filter(name="spare").exists())

    def test_tool_annotations(self) -> None:
        """Deleting and revoking are announced as destructive, every change as a write."""
        tools = {
            tool["name"]: tool["annotations"]
            for tool in self.mcp("root").rpc("tools/list").json()["result"]["tools"]
        }
        for name in ("delete_host", "revoke_host_daemon"):
            self.assertTrue(tools[name]["destructiveHint"], name)
        for name in ("add_host", "set_host", "add_host_token"):
            self.assertFalse(tools[name]["readOnlyHint"], name)
            self.assertFalse(tools[name]["destructiveHint"], name)
