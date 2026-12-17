"""The lab gateway in REST and MCP: ``web`` and ``gateway`` in ``lab_access``,
``web`` on ``add_forward``, ``PATCH`` of a rule and ``set_forward_web``, ``web`` on templates."""

from django.test import override_settings

from apps.api.models import ApiToken
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.api.tests.test_template_admin import TemplateApiCase
from apps.labs.models import PortForward
from apps.labs.tests.test_forwards import ForwardFixture

DOMAIN = "netstudio.example.com"


@override_settings(GATEWAY_DOMAIN=DOMAIN)
class ForwardWebApiTests(ForwardFixture):
    """REST and MCP give the same answers, with the write rules of the Access tab."""

    def setUp(self) -> None:
        """Write tokens of the owner and the reader, a read token of the owner."""
        self.owner_api = ApiClient(make_token(self.owner))
        self.owner_mcp = McpClient(make_token(self.owner, name="mcp"))
        self.reader_api = ApiClient(make_token(self.reader, name="reader"))
        self.read_only = ApiClient(make_token(self.owner, ApiToken.Scope.READ, name="read"))

    def test_lab_access_shows_web_and_gateway(self):
        """A web rule has its address and state; a rule that is not web has none."""
        web = self.rule(node=self.app, port=443, web="https")
        ssh = self.rule(description="SSH", host_port=20001)
        rows = {
            r["id"]: r for r in self.owner_api.get(f"labs/{self.lab.pk}/access").json()["forwards"]
        }
        self.assertEqual(rows[web.pk]["web"], "https")
        self.assertEqual(
            rows[web.pk]["gateway"],
            {"url": f"https://app1-{self.lab.pk}.{DOMAIN}", "state": "lab_not_running"},
        )
        self.assertIsNone(rows[ssh.pk]["gateway"])

    def test_patch_and_the_tool_give_the_same_answer(self):
        """``PATCH`` and ``set_forward_web`` both set ``web`` and answer the rule."""
        rule = self.rule(node=self.app, port=8080)
        rest = self.owner_api.patch(f"labs/{self.lab.pk}/forwards/{rule.pk}", {"web": "http"})
        self.assertEqual(rest.status_code, 200, rest.content)
        tool = self.owner_mcp.tool(
            "set_forward_web", lab_id=self.lab.pk, forward_id=rule.pk, web="http"
        )
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"], rest.json())
        self.assertEqual(rest.json()["forward"]["web"], "http")

    def test_refusals(self):
        """A read share, a read token, another lab's rule, a missing or bad value."""
        rule = self.rule(node=self.app, port=8080)
        path = f"labs/{self.lab.pk}/forwards/{rule.pk}"
        self.assertEqual(self.reader_api.patch(path, {"web": "http"}).status_code, 403)
        self.assertEqual(self.read_only.patch(path, {"web": "http"}).status_code, 403)
        other = PortForward.objects.create(
            lab=self.other, node=self.other_node, node_port=22, host_port=20005
        )
        self.assertEqual(
            self.owner_api.patch(
                f"labs/{self.lab.pk}/forwards/{other.pk}", {"web": "http"}
            ).status_code,
            404,
        )
        self.assertEqual(self.owner_api.patch(path, {}).status_code, 422)
        self.assertEqual(self.owner_api.patch(path, {"web": "ftp"}).status_code, 422)
        rule.refresh_from_db()
        self.assertEqual(rule.web, "none")

    def test_add_forward_takes_web_in_rest_and_mcp(self):
        """``web`` given wins over the template; MCP the same."""
        rest = self.owner_api.post(
            f"labs/{self.lab.pk}/forwards", {"node": "app1", "node_port": 3000, "web": "http"}
        )
        self.assertEqual(rest.status_code, 201, rest.content)
        self.assertEqual(rest.json()["forward"]["web"], "http")
        tool = self.owner_mcp.tool(
            "add_forward", lab_id=self.lab.pk, node="app1", node_port=3001, web="https"
        )
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"]["forward"]["web"], "https")


class TemplateWebApiTests(TemplateApiCase):
    """``web`` on the port forwards of a template, in REST and MCP; absent: unchanged."""

    def test_web_is_written_read_and_kept(self):
        """Created with web, read back, kept by an update without the key, set through MCP."""
        data = self.create(
            port_forwards=[{"port": 4060, "protocol": "tcp", "description": "UI", "web": "https"}]
        )
        self.assertEqual(data["port_forwards"][0]["web"], "https")
        path = f"templates/{data['id']}"
        kept = self.api("root").patch(
            path, {"port_forwards": [{"port": 4060, "protocol": "tcp", "description": "Maestro"}]}
        )
        self.assertEqual(kept.status_code, 200, kept.content)
        self.assertEqual(kept.json()["port_forwards"][0]["web"], "https")
        tool = self.mcp("root").tool(
            "set_template",
            template_id=data["id"],
            port_forwards=[{"port": 4060, "protocol": "tcp", "description": "M", "web": "http"}],
        )
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"]["port_forwards"][0]["web"], "http")

    def test_a_udp_web_port_is_refused(self):
        """The rows refuse a UDP web app."""
        response = self.api("root").post(
            "templates",
            {
                "name": "Lab SR Linux",
                "kind": "nokia_srlinux",
                "if_max": 8,
                "cpu": 2,
                "memory_gb": 4,
                "port_forwards": [{"port": 53, "protocol": "udp", "web": "http"}],
            },
        )
        self.assertEqual(response.status_code, 422, response.content)
