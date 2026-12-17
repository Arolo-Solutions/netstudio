"""Templates in REST and MCP, on the service of the template page: read, create, change,
enable, disable, delete, and the defaults per kind. The form of the page checks the values; the
license file is write-only."""

import base64

from apps.api.mcp.tools import BY_NAME
from apps.api.models import ApiToken
from apps.api.tests.fixtures import ApiFixture
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.models import Template
from apps.catalog.tests.helpers import drop_shipped

LICENSE = "LICENSE-KEY-7f3a9c\nexpires 2027-01-01\n"
SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<rect x="2" y="2" width="20" height="20"/></svg>'
)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class TemplateApiCase(ApiFixture):
    """The fixture, a read token of the administrator, and no template named as the new ones."""

    def setUp(self) -> None:
        """Add the read token of root; drop the shipped templates the tests create again."""
        super().setUp()
        drop_shipped("Lab SR Linux", "Probe")
        self.root_reader = make_token(self.root, ApiToken.Scope.READ, name="root-read")

    def root_read(self) -> ApiClient:
        """The administrator's read token."""
        return ApiClient(self.root_reader)

    def root_read_mcp(self) -> McpClient:
        """The administrator's read token, on MCP."""
        return McpClient(self.root_reader)

    def create(self, **values) -> dict:
        """Create a template through REST and return its answer."""
        body = {
            "name": "Lab SR Linux",
            "kind": "nokia_srlinux",
            "if_max": 8,
            "cpu": 2,
            "memory_gb": 4,
            **values,
        }
        response = self.api("root").post("templates", body)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()


class TemplateCreateTests(TemplateApiCase):
    """``POST /templates`` and ``add_template``."""

    def test_create_with_kind_defaults_and_files(self) -> None:
        """Left-out fields take the kind's values; the license is stored, never returned; the
        icon is cleaned into an SVG; the rows are saved."""
        data = self.create(
            license_file={"name": "srl.lic", "content": LICENSE},
            icon_file={"name": "srl.svg", "content": SVG},
            env=[{"key": "MODE", "value": "lab"}],
            port_forwards=[{"port": 8080, "protocol": "tcp", "description": "web"}],
        )
        template = Template.objects.get(pk=data["id"])
        self.assertEqual((data["vendor"], data["if_pattern"]), ("Nokia", "e1-{n}"))
        self.assertEqual(data["credentials_username"], "admin")
        self.assertEqual(data["category"], "router")
        self.assertEqual([s["service"] for s in data["services"]], ["ssh"])
        self.assertEqual(data["env"], [{"key": "MODE", "value": "lab"}])
        self.assertEqual(template.memory_mb, 4096)
        self.assertEqual(template.get_license(), LICENSE)
        self.assertEqual((data["has_license"], data["license_filename"]), (True, "srl.lic"))
        self.assertTrue(data["has_icon"])
        self.assertTrue(template.icon_svg.startswith("<svg "))
        reads = [
            str(data),
            self.api("root").get(f"templates/{template.pk}").content.decode(),
            self.api("root").get("templates").content.decode(),
            str(self.mcp("root").tool("get_template", template_id=template.pk)),
            str(self.mcp("root").tool("list_templates")),
        ]
        for read in reads:
            self.assertNotIn("LICENSE-KEY", read)
            self.assertNotIn(template.license_encrypted, read)

    def test_create_generic_vm_takes_the_icon_and_interfaces_of_the_kind(self) -> None:
        """The kind's server icon wins over the router icon of its category, as on the page."""
        drop_shipped("Our VM")
        response = self.api("root").post("templates", {"name": "Our VM", "kind": "generic_vm"})
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual((data["category"], data["netmap_type"]), ("router", "server"))
        self.assertEqual((data["if_pattern"], data["if_start"], data["if_max"]), ("eth{n}", 1, 16))
        self.assertFalse(data["config_extraction"])

    def test_mcp_create(self) -> None:
        """add_template answers as REST would; a PNG icon goes as base64."""
        result = self.mcp("root").tool(
            "add_template",
            name="Probe",
            vendor="Arolo",
            kind="linux",
            category="app",
            if_max=1,
            cpu="0.5",
            memory_gb=1,
            volumes=[{"name": "data", "path": "/data"}],
            icon_file={"name": "p.png", "content_base64": base64.b64encode(PNG).decode()},
        )
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual(data["services"], [])
        self.assertFalse(data["config_extraction"])
        self.assertEqual(data["volumes"], [{"name": "data", "path": "/data"}])
        rest = self.api("root").get(f"templates/{data['id']}").json()
        self.assertEqual(rest, data)

    def test_create_refused(self) -> None:
        """A lab user and a read token are refused; nothing is created."""
        body = {"name": "Lab SR Linux", "kind": "nokia_srlinux", "if_max": 8}
        lab_user = self.api().post("templates", body)
        self.assertEqual(lab_user.json()["error"]["code"], "admin_only")
        read = self.root_read().post("templates", body)
        self.assertEqual(read.json()["error"]["code"], "read_only_token")
        tool = self.root_read_mcp().tool("add_template", **body)
        self.assertEqual(tool["structuredContent"]["error"]["code"], "read_only_token")
        detail = self.api().get(f"templates/{self.lab.nodes.first().template_id}")
        self.assertEqual(detail.json()["error"]["code"], "admin_only")
        self.assertFalse(Template.objects.filter(name="Lab SR Linux").exists())

    def test_create_invalid(self) -> None:
        """The form's checks per field and per row (422); malformed values are a 400."""
        body = {"name": "Lab SR Linux", "kind": "nokia_srlinux", "cpu": 2, "memory_gb": 4}
        bad = self.api("root").post(
            "templates",
            {**body, "if_max": 0, "services": [{"service": "ssh", "port": 70000}]},
        )
        self.assertEqual(bad.status_code, 422, bad.content)
        fields = bad.json()["error"]["details"]["fields"]
        self.assertIn("if_max", fields)
        self.assertIn("services[0].port", fields)
        unknown = self.api("root").post("templates", {**body, "slug": "x"})
        self.assertEqual(unknown.status_code, 400)
        not_base64 = self.api("root").post(
            "templates",
            {**body, "if_max": 8, "icon_file": {"name": "x.png", "content_base64": "%%"}},
        )
        self.assertEqual(not_base64.status_code, 400)
        big = self.api("root").post(
            "templates",
            {**body, "if_max": 8, "license_file": {"name": "x", "content": "x" * 300_000}},
        )
        self.assertIn("license_file", big.json()["error"]["details"]["fields"])
        self.assertFalse(Template.objects.filter(name="Lab SR Linux").exists())


class TemplateChangeTests(TemplateApiCase):
    """``PATCH``, ``DELETE``, ``/enabled`` and their tools."""

    def test_update_keeps_what_is_left_out(self) -> None:
        """A field left out keeps its value, the license and the rows too; rows given replace
        them; license_remove drops the license."""
        data = self.create(
            license_file={"name": "srl.lic", "content": LICENSE},
            env=[{"key": "MODE", "value": "lab"}],
        )
        path = f"templates/{data['id']}"
        changed = self.api("root").patch(path, {"cpu": "4", "startup_config": "hostname x"})
        self.assertEqual(changed.status_code, 200, changed.content)
        body = changed.json()
        self.assertEqual((body["cpu"], body["startup_config"]), ("4", "hostname x"))
        self.assertTrue(body["has_license"])
        self.assertEqual(body["env"], [{"key": "MODE", "value": "lab"}])
        self.assertEqual(body["services"], data["services"])
        tool = self.mcp("root").tool(
            "set_template", template_id=data["id"], env=[], license_remove=True
        )
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"]["env"], [])
        self.assertFalse(tool["structuredContent"]["has_license"])
        self.assertEqual(tool["structuredContent"]["cpu"], "4")
        empty = self.api("root").patch(path, {})
        self.assertEqual(empty.status_code, 400)
        read = self.root_read().patch(path, {"cpu": 1})
        self.assertEqual(read.json()["error"]["code"], "read_only_token")

    def test_enable_disable(self) -> None:
        """A disabled template leaves the palette of a lab user; the state given, twice."""
        data = self.create()
        path = f"templates/{data['id']}/enabled"
        off = self.api("root").put(path, {"enabled": False})
        self.assertFalse(off.json()["enabled"])
        again = self.mcp("root").tool("set_template_enabled", template_id=data["id"], enabled=False)
        self.assertFalse(again["structuredContent"]["enabled"])
        palette = {row["id"] for row in self.api().get("templates").json()["results"]}
        self.assertNotIn(data["id"], palette)
        on = self.api("root").put(path, {"enabled": True})
        self.assertTrue(on.json()["enabled"])
        flip = self.api("root").put(path, {})
        self.assertEqual(flip.status_code, 400)
        refused = self.api().put(path, {"enabled": False})
        self.assertEqual(refused.json()["error"]["code"], "admin_only")

    def test_delete(self) -> None:
        """An unused template is deleted; one a lab uses is refused (409 in_use)."""
        data = self.create()
        done = self.api("root").delete(f"templates/{data['id']}")
        self.assertEqual(done.json(), {"deleted": "Lab SR Linux"})
        used = self.lab.nodes.first().template_id
        refused = self.mcp("root").tool("delete_template", template_id=used)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "in_use")
        self.assertTrue(Template.objects.filter(pk=used).exists())
        self.assertTrue(BY_NAME["delete_template"].definition()["annotations"]["destructiveHint"])

    def test_defaults(self) -> None:
        """The values of each kind and category, the same in REST and MCP."""
        rest = self.root_read().get("template-defaults").json()
        self.assertEqual(rest["kinds"]["nokia_srlinux"]["if_pattern"], "e1-{n}")
        self.assertEqual(rest["categories"]["app"]["services"], [])
        tool = self.root_read_mcp().tool("get_template_defaults")
        self.assertEqual(tool["structuredContent"], rest)
        refused = self.api().get("template-defaults")
        self.assertEqual(refused.status_code, 403)
