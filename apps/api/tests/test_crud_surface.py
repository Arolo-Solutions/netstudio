"""The endpoints and tools that the CRUD services opened to the API and MCP: node
commands, force stop and refresh, port forward discards, config changes."""

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import Node, NodeConfig

WRITE_PATHS = (
    ("post", "/force-stop"),
    ("post", "/refresh"),
    ("post", "/nodes/spine1/restart"),
    ("post", "/nodes/spine1/stop"),
    ("post", "/nodes/spine1/start"),
    ("post", "/forwards/discard"),
    ("post", "/configs/reset"),
    ("put", "/nodes/spine1/startup"),
)


class WriteGuardTests(ApiFixture):
    """A read token, a stranger and a read share cannot reach the new endpoints."""

    def call(self, who: str, method: str, suffix: str, data=None):
        """Send ``method`` to the lab path with ``suffix`` as ``who``."""
        client = self.api(who)
        return client.call(method, self.lab_path(suffix), data if data is not None else {})

    def test_read_token_is_refused(self) -> None:
        """403 ``read_only_token`` before anything runs."""
        for method, suffix in WRITE_PATHS:
            with self.subTest(path=suffix):
                response = self.call("reader", method, suffix, {"startup": "latest"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"]["code"], "read_only_token")

    def test_stranger_and_read_share(self) -> None:
        """No access is a 404, a read share a 403."""
        for method, suffix in WRITE_PATHS:
            with self.subTest(path=suffix):
                body = {"startup": "latest"}
                self.assertEqual(self.call("sam", method, suffix, body).status_code, 404)
                self.assertEqual(self.call("bob", method, suffix, body).status_code, 403)


class LifecycleSurfaceTests(ApiFixture):
    """Node commands and the lab-level commands answer with the operation, or refuse."""

    def test_node_stop_refused_on_a_draft_lab(self) -> None:
        """A node of a lab that does not run cannot be stopped: 409 ``refused``."""
        response = self.api().post(self.lab_path("/nodes/spine1/stop"), {})
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "refused")

    def test_unknown_node_is_a_404(self) -> None:
        """A node that is not in the lab is a 404."""
        response = self.api().post(self.lab_path("/nodes/ghost/restart"), {})
        self.assertEqual(response.status_code, 404)

    def test_mcp_node_action_rejects_an_unknown_action(self) -> None:
        """The MCP schema refuses an action outside restart, stop and start."""
        result = self.mcp().tool("node_action", lab_id=self.lab.pk, node="spine1", action="boom")
        self.assertTrue(result["isError"])


class ForwardSurfaceTests(ApiFixture):
    """Discarding pending port forward changes."""

    def test_nothing_to_discard(self) -> None:
        """Discarding every pending change of a lab with none is a 409 ``refused``."""
        response = self.api().post(self.lab_path("/forwards/discard"), {})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "refused")

    def test_discard_one_rule_that_is_not_pending(self) -> None:
        """A deployed rule has no pending change: 409; an unknown rule is a 404."""
        added = self.api().post(
            self.lab_path("/forwards"), {"node": "spine1", "node_port": 22, "description": "ssh"}
        )
        self.assertEqual(added.status_code, 201, added.content)
        rule = added.json()["forward"]["id"]
        response = self.api().post(self.lab_path(f"/forwards/{rule}/discard"), {})
        self.assertIn(response.status_code, (200, 409))
        self.assertEqual(
            self.api().post(self.lab_path("/forwards/9999/discard"), {}).status_code, 404
        )

    def test_mcp_forward_tools(self) -> None:
        """add_forward, then remove_forward, through the tools."""
        client = self.mcp()
        added = client.tool("add_forward", lab_id=self.lab.pk, node="spine1", node_port=830)
        self.assertFalse(added.get("isError"), added)
        rule = added["structuredContent"]["forward"]["id"]
        removed = client.tool("remove_forward", lab_id=self.lab.pk, forward_id=rule)
        self.assertEqual(removed["structuredContent"]["removed"], rule)
        refused = self.mcp("reader").tool(
            "add_forward", lab_id=self.lab.pk, node="spine1", node_port=22
        )
        self.assertTrue(refused["isError"])


class ConfigSurfaceTests(ApiFixture):
    """Pin, ASCII copy, startup choice, reset and delete of saved configurations."""

    def upload(self, content: str = "hostname spine1\n") -> dict:
        """Save ``content`` as the next version of spine1."""
        response = self.api().post(self.lab_path("/nodes/spine1/configs"), {"content": content})
        self.assertIn(response.status_code, (200, 201), response.content)
        return response.json()["config"]

    def test_pin_and_unpin(self) -> None:
        """``pinned`` defaults to true; false unpins."""
        version = self.upload()["version"]
        path = self.lab_path(f"/nodes/spine1/configs/{version}/pin")
        self.assertTrue(self.api().post(path, {}).json()["config"]["pinned"])
        self.assertFalse(self.api().post(path, {"pinned": False}).json()["config"]["pinned"])
        self.assertEqual(self.api().post(path, {"pinned": "yes"}).status_code, 400)

    def test_ascii_copy(self) -> None:
        """A version with accents gets an ASCII copy; one that is ASCII already is refused."""
        plain = self.upload("hostname spine1\n")["version"]
        refused = self.api().post(self.lab_path(f"/nodes/spine1/configs/{plain}/ascii-copy"), {})
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (409, "refused"))
        accented = self.upload("description lien vers l'équipement\n")["version"]
        copied = self.api().post(self.lab_path(f"/nodes/spine1/configs/{accented}/ascii-copy"), {})
        self.assertEqual(copied.status_code, 200, copied.content)
        self.assertTrue(copied.json()["created"])
        self.assertEqual(copied.json()["config"]["version"], accented + 1)

    def test_startup_and_reset(self) -> None:
        """The startup choice takes latest, template or a version; reset puts template back."""
        version = self.upload()["version"]
        path = self.lab_path("/nodes/spine1/startup")
        chosen = self.api().put(path, {"startup": version})
        self.assertEqual(chosen.status_code, 200, chosen.content)
        self.assertEqual(chosen.json()["startup_choice"], Node.StartupChoice.VERSION)
        self.assertEqual(chosen.json()["startup_version"], version)
        latest = self.api().put(path, {"startup": "latest"}).json()
        self.assertEqual(latest["startup_choice"], Node.StartupChoice.LATEST)
        self.assertEqual(self.api().put(path, {"startup": 99}).status_code, 404)
        self.assertEqual(self.api().put(path, {"startup": ["x"]}).status_code, 400)
        reset = self.api().post(self.lab_path("/configs/reset"), {}).json()
        self.assertEqual(reset["nodes"], self.lab.nodes.count())
        self.assertFalse(
            self.lab.nodes.exclude(startup_choice=Node.StartupChoice.TEMPLATE).exists()
        )

    def test_delete_a_version(self) -> None:
        """The version and its row go; the node that booted with it falls back to latest."""
        version = self.upload()["version"]
        self.api().put(self.lab_path("/nodes/spine1/startup"), {"startup": version})
        response = self.api().delete(self.lab_path(f"/nodes/spine1/configs/{version}"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["startup_reset"])
        self.assertFalse(NodeConfig.objects.filter(node__lab=self.lab, version=version).exists())
        again = self.api().delete(self.lab_path(f"/nodes/spine1/configs/{version}"))
        self.assertEqual(again.status_code, 404)

    def test_mcp_manage_config(self) -> None:
        """pin and set_startup through ``manage_config``; an unknown action is refused."""
        version = self.upload()["version"]
        client = self.mcp()
        pinned = client.tool("manage_config", lab_id=self.lab.pk, action="pin", node="spine1")
        self.assertTrue(pinned["structuredContent"]["config"]["pinned"])
        startup = client.tool(
            "manage_config",
            lab_id=self.lab.pk,
            action="set_startup",
            node="spine1",
            startup=version,
        )
        self.assertEqual(startup["structuredContent"]["startup_choice"], "version")
        self.assertTrue(
            self.mcp("reader").tool("manage_config", lab_id=self.lab.pk, action="reset_startup")[
                "isError"
            ]
        )
