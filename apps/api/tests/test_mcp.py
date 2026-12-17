"""MCP endpoint ``/mcp``: JSON-RPC envelope, auth, tools and resources."""

import json
from unittest import mock

from apps.api.mcp.tools import TOOLS
from apps.api.tests.fixtures import ApiFixture
from apps.api.tests.helpers import McpClient
from apps.labs.models import Lab
from apps.operations.models import Operation


class EnvelopeTests(ApiFixture):
    """Transport and JSON-RPC rules."""

    def test_initialize_and_ping(self) -> None:
        """initialize echoes a supported version and lists the capabilities; ping answers {}."""
        client = self.mcp("reader")
        response = client.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        result = response.json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        self.assertEqual(result["serverInfo"]["name"], "netstudio")
        self.assertNotIn("Mcp-Session-Id", response)
        newer = client.rpc("initialize", {"protocolVersion": "2099-01-01"}).json()["result"]
        self.assertEqual(newer["protocolVersion"], "2025-11-25")
        self.assertEqual(client.rpc("ping").json(), {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_auth(self) -> None:
        """No token or a bad one: 401 with WWW-Authenticate: Bearer."""
        for token in (None, "nst_nope"):
            with self.subTest(token=token):
                response = McpClient(token).rpc("ping")
                self.assertEqual(response.status_code, 401)
                self.assertTrue(response["WWW-Authenticate"].startswith("Bearer"))

    def test_get_and_delete_405(self) -> None:
        """No SSE stream and no session: GET and DELETE answer 405 with Allow: POST."""
        client = self.mcp()
        for method in ("get", "delete"):
            response = getattr(client.client, method)("/mcp", headers=client.headers())
            self.assertEqual(response.status_code, 405)
            self.assertEqual(response["Allow"], "POST")

    def test_errors(self) -> None:
        """Parse error, batch, unknown method, bad params, notification."""
        client = self.mcp()
        post = lambda body: client.client.post(  # noqa: E731
            "/mcp", body, content_type="application/json", headers=client.headers()
        )
        response = post("{")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, -32700))
        batch = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        response = post(batch)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, -32600))
        self.assertEqual(client.rpc("nope/nope").json()["error"]["code"], -32601)
        self.assertEqual(client.rpc("server/discover").json()["error"]["code"], -32601)
        self.assertEqual(client.rpc("tools/call", {"name": "nope"}).json()["error"]["code"], -32602)
        response = post(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual((response.status_code, response.content), (202, b""))
        for answer in ({"result": {}}, {"error": {"code": 1, "message": "x"}}):
            response = post(json.dumps({"jsonrpc": "2.0", "id": 7, **answer}))
            self.assertEqual((response.status_code, response.content), (202, b""))
        response = post(json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}))
        self.assertEqual(response.json()["error"]["code"], -32600)

    def test_protocol_version_header_and_origin(self) -> None:
        """An unknown MCP-Protocol-Version is a 400; a foreign Origin a 403."""
        client = self.mcp()
        response = client.rpc("ping", headers={"MCP-Protocol-Version": "1999-01-01"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            client.rpc("ping", headers={"MCP-Protocol-Version": "2025-06-18"}).status_code, 200
        )
        response = client.rpc("ping", headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            client.rpc("ping", headers={"Origin": "http://localhost:8005"}).status_code, 200
        )
        with self.settings(ALLOWED_HOSTS=["*"]):
            response = client.rpc("ping", headers={"Origin": "https://evil.example"})
            self.assertEqual(response.status_code, 403)
            response = client.rpc("ping", headers={"Origin": "http://testserver"})
            self.assertEqual(response.status_code, 200)

    def test_body_cap(self) -> None:
        """A message over the MCP cap is refused with 413; a 3 MB one goes through."""
        client = self.mcp()
        with mock.patch("apps.api.views.mcp.MCP_BODY_LIMIT", 100):
            response = client.rpc("ping", {"pad": "x" * 200})
        self.assertEqual(response.status_code, 413)
        result = client.tool(
            "node_config",
            lab_id=self.lab.pk,
            action="upload",
            node="leaf1",
            content="y" * (3 * 1024 * 1024),
        )
        self.assertFalse(result["isError"], str(result)[:200])

    def test_internal_error_hides_details(self) -> None:
        """An unexpected exception in a tool: -32603 with the request id, no traceback."""
        with (
            mock.patch(
                "apps.api.services.actions.lifecycle.serialize.lab_live_state",
                side_effect=RuntimeError("db password=hunter2"),
            ),
            self.assertLogs("apps.api.mcp.server", "ERROR"),
        ):
            response = self.mcp().rpc(
                "tools/call", {"name": "lab_state", "arguments": {"lab_id": self.lab.pk}}
            )
        error = response.json()["error"]
        self.assertEqual(error["code"], -32603)
        self.assertNotIn("hunter2", json.dumps(error))
        self.assertNotIn("Traceback", json.dumps(error))


class ToolTests(ApiFixture):
    """tools/list and tools/call: the API actions with the same access rules."""

    def test_list(self) -> None:
        """Every tool has a schema and annotations; read-only tools say so."""
        tools = self.mcp("reader").rpc("tools/list").json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        for expected in (
            "list_labs",
            "get_lab",
            "create_lab",
            "import_lab",
            "get_topology",
            "add_node",
            "remove_node",
            "add_link",
            "remove_link",
            "set_node",
            "validate_lab",
            "start_lab",
            "stop_lab",
            "lab_state",
            "wait_operation",
            "lab_access",
            "node_config",
            "git_status",
            "git_commit",
            "git_pull",
            "list_hosts",
            "list_templates",
            "list_images",
            "pull_image",
            "delete_lab",
            "duplicate_lab",
        ):
            self.assertIn(expected, names)
        by_name = {tool["name"]: tool for tool in tools}
        self.assertTrue(by_name["get_lab"]["annotations"]["readOnlyHint"])
        self.assertFalse(by_name["start_lab"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["remove_node"]["annotations"]["destructiveHint"])
        self.assertTrue(by_name["stop_lab"]["annotations"]["destructiveHint"])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
        self.assertEqual(len(tools), len(TOOLS))

    def test_read_tools(self) -> None:
        """Lists, lab, topology, state, access, configs, templates for a reader."""
        client = self.mcp("bob")
        labs = client.tool("list_labs")
        self.assertFalse(labs["isError"])
        self.assertEqual(labs["structuredContent"]["count"], 1)
        self.assertEqual(json.loads(labs["content"][0]["text"])["count"], 1)
        for name in (
            "get_lab",
            "get_topology",
            "lab_state",
            "lab_access",
            "validate_lab",
            "git_status",
        ):
            with self.subTest(name=name):
                self.assertFalse(client.tool(name, lab_id=self.lab.pk)["isError"])
        self.assertFalse(client.tool("node_config", lab_id=self.lab.pk)["isError"])
        self.assertFalse(client.tool("list_templates")["isError"])
        self.assertFalse(client.tool("list_hosts")["isError"])

    def test_no_access_is_not_found(self) -> None:
        """sam gets not_found for the lab, as for a lab that does not exist."""
        result = self.mcp("sam").tool("get_lab", lab_id=self.lab.pk)
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "not_found")

    def test_read_token_refused_on_writes(self) -> None:
        """A read token: every write tool is refused, node_config get still works."""
        client = self.mcp("reader")
        result = client.tool("start_lab", lab_id=self.lab.pk)
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "read_only_token")
        result = client.tool(
            "node_config", lab_id=self.lab.pk, action="upload", node="spine1", content="x"
        )
        self.assertEqual(result["structuredContent"]["error"]["code"], "read_only_token")
        self.assertFalse(client.tool("node_config", lab_id=self.lab.pk)["isError"])
        self.assertFalse(Operation.objects.filter(kind="lab_start").exists())

    def test_argument_types(self) -> None:
        """Arguments are checked against the input schema; a cpu that is not a number is an
        issue of the field cpu (invalid), as in the studio."""
        client = self.mcp()
        for name, arguments, text in (
            ("get_lab", {"lab_id": "one"}, "lab_id must be integer"),
            ("stop_lab", {"lab_id": self.lab.pk, "mode": "nuke"}, "mode must be one of"),
            ("wait_operation", {"operation_id": 1, "timeout": 99}, "at most 20"),
            ("add_node", {"lab_id": self.lab.pk, "template": "srl", "cpu": "abc"}, "number"),
            ("git_commit", {"lab_id": self.lab.pk, "nodes": [1]}, "nodes[0] must be string"),
            ("list_labs", {"page": True}, "page must be integer"),
        ):
            with self.subTest(name=name):
                result = client.tool(name, **arguments)
                self.assertTrue(result["isError"])
                self.assertEqual(result["structuredContent"]["error"]["code"], "bad_arguments")
                self.assertIn(text, result["structuredContent"]["error"]["message"])
        for cpu in ("abc", "NaN"):
            result = client.tool("set_node", lab_id=self.lab.pk, node="spine1", fields={"cpu": cpu})
            error = result["structuredContent"]["error"]
            self.assertEqual(error["code"], "invalid", cpu)
            self.assertIn(
                ("cpu", "not_a_number"),
                [(issue["field"], issue["code"]) for issue in error["details"]["errors"]],
            )

    def test_bad_arguments(self) -> None:
        """A missing required argument or an unknown one is a tool error, nothing runs."""
        result = self.mcp().tool("get_lab")
        self.assertTrue(result["isError"])
        result = self.mcp().tool("get_lab", lab_id=self.lab.pk, nope=1)
        self.assertEqual(result["structuredContent"]["error"]["code"], "bad_arguments")

    def test_build_a_lab(self) -> None:
        """create_lab, add_node twice, add_link, set_node, remove_link, remove_node."""
        client = self.mcp()
        created = client.tool("create_lab", name="mcp-lab", host=self.host.name)
        self.assertFalse(created["isError"], created)
        lab_id = created["structuredContent"]["id"]
        first = client.tool("add_node", lab_id=lab_id, template="srl")
        self.assertFalse(first["isError"], first)
        self.assertIn("r1", first["structuredContent"]["changed"])
        second = client.tool("add_node", lab_id=lab_id, template="srl", name="r2")
        version = second["structuredContent"]["topology_version"]
        link = client.tool("add_link", lab_id=lab_id, a_node="r1", b_node="r2")
        self.assertFalse(link["isError"], link)
        self.assertIn("r1:e1-1 - r2:e1-1", link["structuredContent"]["changed"])
        stale = client.tool(
            "set_node",
            lab_id=lab_id,
            node="r1",
            fields={"memory_mb": 2048},
            expected_version=version,
        )
        self.assertEqual(stale["structuredContent"]["error"]["code"], "conflict")
        changed = client.tool(
            "set_node",
            lab_id=lab_id,
            node="r1",
            fields={"memory_mb": 2048, "image": "ghcr.io/nokia/srlinux:25.10.5"},
        )
        self.assertFalse(changed["isError"], changed)
        lab = Lab.objects.get(pk=lab_id)
        r1 = lab.nodes.get(name="r1")
        self.assertEqual(
            (r1.memory_mb, r1.image_reference), (2048, "ghcr.io/nokia/srlinux:25.10.5")
        )
        unknown = client.tool("set_node", lab_id=lab_id, node="r1", fields={"owner": 1})
        self.assertTrue(unknown["isError"])
        self.assertFalse(
            client.tool("remove_link", lab_id=lab_id, a_node="r1", b_node="r2")["isError"]
        )
        self.assertEqual(lab.links.count(), 0)
        self.assertFalse(client.tool("remove_node", lab_id=lab_id, node="r2")["isError"])
        self.assertEqual(list(lab.nodes.values_list("name", flat=True)), ["r1"])
        missing = client.tool("add_node", lab_id=lab_id, template="no-such")
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")
        # A name containerlab refuses is saved, with the error the start would stop on.
        invalid = client.tool("set_node", lab_id=lab_id, node="r1", fields={"name": "Bad!"})
        self.assertFalse(invalid["isError"], invalid)
        self.assertTrue(invalid["structuredContent"]["errors"])
        self.assertFalse(client.tool("validate_lab", lab_id=lab_id)["structuredContent"]["ok"])

    def test_edit_refused_for_reader_and_on_running_lab(self) -> None:
        """bob (read share) cannot edit; a deployed lab is read_only."""
        result = self.mcp("bob").tool("add_node", lab_id=self.lab.pk, template="srl")
        self.assertEqual(result["structuredContent"]["error"]["code"], "lab_read_only")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        result = self.mcp().tool("add_node", lab_id=self.lab.pk, template="srl")
        self.assertEqual(result["structuredContent"]["error"]["code"], "read_only")

    def test_start_and_wait(self) -> None:
        """start_lab returns the operation; wait_operation times out while it runs."""
        result = self.mcp("carol").tool("start_lab", lab_id=self.lab.pk)
        self.assertFalse(result["isError"], result)
        operation_id = result["structuredContent"]["operation"]["id"]
        self.assertEqual(Operation.objects.get(pk=operation_id).api_token_name, "carol-agent")
        waited = self.mcp("bob").tool("wait_operation", operation_id=operation_id, timeout=0)
        self.assertTrue(waited["structuredContent"]["timed_out"])
        self.assertTrue(waited["structuredContent"]["active"])
        Operation.objects.filter(pk=operation_id).update(status="succeeded")
        waited = self.mcp("bob").tool("wait_operation", operation_id=operation_id, timeout=5)
        self.assertFalse(waited["structuredContent"]["timed_out"])
        self.assertEqual(
            self.mcp("sam").tool("wait_operation", operation_id=operation_id)["structuredContent"][
                "error"
            ]["code"],
            "not_found",
        )

    def test_lab_tools_of_the_live_test(self) -> None:
        """lab_state has the state at the top; duplicate_lab and delete_lab (admin access)."""
        state = self.mcp("bob").tool("lab_state", lab_id=self.lab.pk)["structuredContent"]
        self.assertEqual((state["state"], state["ready"]), ("draft", False))
        self.assertEqual(state["node_counts"], {"not_deployed": 2})
        refused = self.mcp("bob").tool("duplicate_lab", lab_id=self.lab.pk, name="bob-copy")
        self.assertTrue(refused["isError"], refused)
        copy = self.mcp("carol").tool("duplicate_lab", lab_id=self.lab.pk, name="carol-copy")
        self.assertFalse(copy["isError"], copy)
        copy_id = copy["structuredContent"]["lab"]["id"]
        refused = self.mcp("carol").tool("delete_lab", lab_id=self.lab.pk)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "lab_admin_only")
        deleted = self.mcp("carol").tool("delete_lab", lab_id=copy_id)
        self.assertTrue(deleted["structuredContent"]["deleted"], deleted)
        self.assertFalse(Lab.objects.filter(pk=copy_id).exists())
        tools = {t["name"]: t for t in self.mcp().rpc("tools/list").json()["result"]["tools"]}
        self.assertTrue(tools["delete_lab"]["annotations"]["destructiveHint"])

    def test_pull_image_and_hint(self) -> None:
        """pull_image is for administrators; an image missing says how to pull it."""
        from apps.catalog.models import Image, Registry

        refused = self.mcp().tool("pull_image", repository="nginx", tag="1.29")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "admin_only")
        Registry.objects.get_or_create(
            name="Docker Hub", defaults={"url": "registry-1.docker.io", "is_default": True}
        )
        pulling = Image.objects.first()
        Image.objects.filter(pk=pulling.pk).update(status=Image.Status.PULLING)
        with mock.patch("apps.catalog.images.services.crud.start_pull") as start:
            start.return_value = Image.objects.get(pk=pulling.pk)
            result = self.mcp("root").tool("pull_image", repository="nginx", tag="1.29")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["image"]["status"], "pulling")
        rows = self.mcp().tool("list_images")["structuredContent"]["results"]
        self.assertIn("pulling", {row["status"] for row in rows})
        self.mcp().tool(
            "set_node",
            lab_id=self.lab.pk,
            node="spine1",
            fields={"image": "nowhere.example.net/none:1"},
        )
        checked = self.mcp().tool("validate_lab", lab_id=self.lab.pk)["structuredContent"]
        missing = [i for i in checked["errors"] if i["code"] == "image_missing"]
        self.assertTrue(missing)
        self.assertIn("pull_image", missing[0]["message"])

    def test_waits_are_capped(self) -> None:
        """Over the per-user or the server cap, wait_operation answers at once."""
        from django.core.cache import cache

        result = self.mcp("carol").tool("start_lab", lab_id=self.lab.pk)
        operation_id = result["structuredContent"]["operation"]["id"]
        cache.set(f"api-wait:user:{self.bob.pk}", 2, 60)
        waited = self.mcp("bob").tool("wait_operation", operation_id=operation_id, timeout=20)
        data = waited["structuredContent"]
        self.assertEqual((data["waited"], data["timed_out"]), (False, True))
        self.assertIn("Too many waits", data["wait_refused"])
        cache.delete(f"api-wait:user:{self.bob.pk}")
        with self.settings(API_WAITS_TOTAL=1):
            cache.set("long-wait:all", 1, 60)
            data = self.mcp("bob").tool("wait_operation", operation_id=operation_id)
            self.assertFalse(data["structuredContent"]["waited"])
            cache.delete("long-wait:all")
        with mock.patch("apps.api.services.actions.lifecycle.time.sleep") as sleep:
            data = self.mcp("bob").tool("wait_operation", operation_id=operation_id, timeout=2)
        self.assertTrue(data["structuredContent"]["waited"])
        self.assertTrue(sleep.called)
        self.assertEqual(cache.get(f"api-wait:user:{self.bob.pk}"), 0)

    def test_git_fetch_needs_write(self) -> None:
        """git_status with fetch calls the Git server: a reader is refused, a read is not."""
        self.assertFalse(self.mcp("bob").tool("git_status", lab_id=self.lab.pk)["isError"])
        refused = self.mcp("bob").tool("git_status", lab_id=self.lab.pk, fetch=True)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "lab_read_only")
        refused = self.mcp("reader").tool("git_status", lab_id=self.lab.pk, fetch=True)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "read_only_token")

    def test_node_config_upload_and_get(self) -> None:
        """node_config upload saves a version; get reads it back."""
        client = self.mcp("carol")
        saved = client.tool(
            "node_config",
            lab_id=self.lab.pk,
            action="upload",
            node="leaf1",
            content="hostname leaf1\n",
        )
        self.assertFalse(saved["isError"], saved)
        read = client.tool("node_config", lab_id=self.lab.pk, node="leaf1")
        self.assertEqual(read["structuredContent"]["content"], "hostname leaf1\n")

    def test_get_node_config_is_announced_read_only(self) -> None:
        """get_node_config reads what node_config get reads, with a read token, and says it
        changes nothing; node_config, which also writes, does not."""
        self.mcp("carol").tool(
            "node_config", lab_id=self.lab.pk, action="upload", node="leaf1", content="h\n"
        )
        client = self.mcp("reader")
        one = client.tool("get_node_config", lab_id=self.lab.pk, node="leaf1")
        self.assertEqual(
            one["structuredContent"],
            client.tool("node_config", lab_id=self.lab.pk, node="leaf1")["structuredContent"],
        )
        every = client.tool("get_node_config", lab_id=self.lab.pk)
        self.assertFalse(every["isError"], every)
        tools = {t["name"]: t for t in client.rpc("tools/list").json()["result"]["tools"]}
        self.assertTrue(tools["get_node_config"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["node_config"]["annotations"]["readOnlyHint"])
        missing = self.mcp("sam").tool("get_node_config", lab_id=self.lab.pk)
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")

    def test_list_lab_packs_is_announced_read_only(self) -> None:
        """list_lab_packs reads what lab_packs list reads, with a read token, and says it
        changes nothing; lab_packs, which also writes, does not."""
        from apps.catalog.tests.test_packs import make_pack
        from apps.labs.services import lab_packs

        lab_packs.add_pack(self.lab, make_pack("Kit"))
        client = self.mcp("reader")
        listed = client.tool("list_lab_packs", lab_id=self.lab.pk)
        self.assertFalse(listed["isError"], listed)
        self.assertEqual(listed["structuredContent"]["results"][0]["name"], "Kit")
        self.assertEqual(
            listed["structuredContent"],
            client.tool("lab_packs", lab_id=self.lab.pk)["structuredContent"],
        )
        tools = {t["name"]: t for t in client.rpc("tools/list").json()["result"]["tools"]}
        self.assertTrue(tools["list_lab_packs"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["lab_packs"]["annotations"]["readOnlyHint"])
        missing = self.mcp("sam").tool("list_lab_packs", lab_id=self.lab.pk)
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")

    def test_reads_of_the_host_are_announced_as_they_are(self) -> None:
        """node_logs and volume_files act on the host and are recorded: writes, refused to a
        read token before they run; read_result changes nothing (read-only, idempotent) but
        still needs a write token, as the request did."""
        tools = {t["name"]: t for t in self.mcp().rpc("tools/list").json()["result"]["tools"]}
        for name in ("node_logs", "volume_files"):
            with self.subTest(name=name):
                self.assertFalse(tools[name]["annotations"]["readOnlyHint"])
                self.assertFalse(tools[name]["annotations"]["destructiveHint"])
        self.assertTrue(tools["read_result"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["read_result"]["annotations"]["idempotentHint"])
        client = self.mcp("reader")
        for name, args in [
            ("node_logs", {"node": "leaf1"}),
            ("volume_files", {"volume_id": 1}),
            ("read_result", {"operation_id": 1}),
        ]:
            with self.subTest(name=name):
                refused = client.tool(name, lab_id=self.lab.pk, **args)
                self.assertEqual(refused["structuredContent"]["error"]["code"], "read_only_token")
        refused = self.mcp("bob").tool("node_logs", lab_id=self.lab.pk, node="leaf1")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "lab_read_only")

    def test_import_lab(self) -> None:
        """import_lab creates a lab from .clab.yml text."""
        from apps.api.tests.test_rest import CLAB

        result = self.mcp().tool("import_lab", text=CLAB, host=self.host.pk)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["lab"]["node_count"], 2)
        # replace: the same lab gets the topology of the file again (owner meeting 2026-11-06).
        lab_id = result["structuredContent"]["lab"]["id"]
        again = self.mcp().tool("import_lab", text=CLAB, replace=lab_id)
        self.assertFalse(again["isError"], again)
        self.assertEqual(again["structuredContent"]["lab"]["id"], lab_id)
        missing = self.mcp().tool("import_lab", text=CLAB)
        self.assertTrue(missing["isError"])


class ResourceTests(ApiFixture):
    """resources/list and resources/read."""

    def test_list_and_read(self) -> None:
        """The user guide and the .clab.yml of the visible labs; others are not found."""
        client = self.mcp("bob")
        resources = client.rpc("resources/list").json()["result"]["resources"]
        uris = {item["uri"] for item in resources}
        self.assertIn("netstudio://docs/user-guide", uris)
        self.assertIn(f"netstudio://labs/{self.lab.pk}/clab.yml", uris)
        guide = client.rpc("resources/read", {"uri": "netstudio://docs/user-guide"}).json()
        self.assertIn("NetStudio", guide["result"]["contents"][0]["text"])
        clab = client.rpc("resources/read", {"uri": f"netstudio://labs/{self.lab.pk}/clab.yml"})
        self.assertIn("topology:", clab.json()["result"]["contents"][0]["text"])
        hidden = self.mcp("sam").rpc(
            "resources/read", {"uri": f"netstudio://labs/{self.lab.pk}/clab.yml"}
        )
        self.assertEqual(hidden.json()["error"]["code"], -32002)
        self.assertNotIn(
            f"netstudio://labs/{self.lab.pk}/clab.yml",
            str(self.mcp("sam").rpc("resources/list").json()),
        )
        templates = client.rpc("resources/templates/list").json()["result"]
        self.assertEqual(
            templates["resourceTemplates"][0]["uriTemplate"], "netstudio://labs/{lab_id}/clab.yml"
        )
