"""Registries in REST and MCP, on the service of the Registries tab and the pull dialog: list,
declare, change, delete, test, and browse the repositories and the tags of one. No test reaches
the network: the registry client goes to an ``httpx.MockTransport``."""

from unittest import mock

import httpx
from django.core.cache import cache

from apps.api.models import ApiToken
from apps.api.tests.fixtures import ApiFixture
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.images.services import registry as client
from apps.catalog.models import Image, Registry

SECRET = "pull-s3cret-value"


def fake_registry(seen: list | None = None) -> httpx.MockTransport:
    """A registry that accepts any credentials, lists two repositories and their tags."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path == "/v2/":
            return httpx.Response(200)
        if path == "/v2/_catalog":
            return httpx.Response(200, json={"repositories": ["netos/ceos", "netos/crpd", "tool"]})
        if path == "/v2/netos/ceos/tags/list":
            return httpx.Response(200, json={"tags": ["4.32.0F", "4.33.1F", "latest"]})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class RegistryApiCase(ApiFixture):
    """The fixture, a root read token, an empty browse cache and the fake registry."""

    def setUp(self) -> None:
        """Add the read token of the administrator; route the registry calls to the fake."""
        super().setUp()
        self.root_reader = make_token(self.root, ApiToken.Scope.READ, name="root-read")
        cache.clear()
        self.addCleanup(cache.clear)
        patcher = mock.patch.object(client, "TRANSPORT", fake_registry())
        patcher.start()
        self.addCleanup(patcher.stop)

    def root_read(self) -> ApiClient:
        """The administrator's read token."""
        return ApiClient(self.root_reader)

    def root_read_mcp(self) -> McpClient:
        """The administrator's read token, on MCP."""
        return McpClient(self.root_reader)

    def declare(self, **values) -> dict:
        """Declare a registry through REST and return its answer."""
        body = {"name": "Arolo", "url": "registry.example.com", **values}
        response = self.api("root").post("images/registries", body)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()


class RegistryCreateTests(RegistryApiCase):
    """``POST /images/registries`` and ``add_registry``."""

    def test_create_with_secret(self) -> None:
        """The dialog's rules: the URL is normalised, the registry tested; the secret is stored
        encrypted and never returned by the answer, the list or the detail."""
        data = self.declare(
            url="https://Registry.Example.com/x", auth="basic", username="pull", secret=SECRET
        )
        registry = Registry.objects.get(pk=data["id"])
        self.assertEqual(registry.url, "registry.example.com")
        self.assertEqual(registry.get_secret(), SECRET)
        self.assertTrue(data["has_secret"])
        self.assertTrue(data["test"]["ok"], data)
        self.assertTrue(data["last_test"]["ok"])
        reads = [
            str(data),
            self.api("root").get("images/registries").content.decode(),
            self.api("root").get(f"images/registries/{registry.pk}").content.decode(),
            str(self.mcp("root").tool("list_registries")),
            str(self.mcp("root").tool("get_registry", registry_id=registry.pk)),
        ]
        for read in reads:
            self.assertNotIn(SECRET, read)
            self.assertNotIn(registry.secret_encrypted, read)

    def test_create_refused(self) -> None:
        """A lab user and a read token are refused; nothing is declared."""
        body = {"name": "Arolo", "url": "registry.example.com"}
        refused = self.api().post("images/registries", body)
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["error"]["code"], "admin_only")
        read = self.root_read().post("images/registries", body)
        self.assertEqual(read.json()["error"]["code"], "read_only_token")
        self.assertFalse(Registry.objects.filter(url="registry.example.com").exists())

    def test_create_invalid(self) -> None:
        """Per field (422): credentials without a secret, a bad URL; an unknown field is 400."""
        response = self.api("root").post(
            "images/registries",
            {"name": "Arolo", "url": "not a host!", "auth": "basic", "username": "pull"},
        )
        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("url", response.json()["error"]["details"]["fields"])
        missing = self.api("root").post(
            "images/registries",
            {"name": "Arolo", "url": "r.example.com", "auth": "basic", "username": "pull"},
        )
        self.assertIn("secret", missing.json()["error"]["details"]["fields"])
        unknown = self.api("root").post(
            "images/registries", {"name": "x", "url": "r.example.com", "is_default": True}
        )
        self.assertEqual(unknown.status_code, 400)
        self.assertFalse(Registry.objects.filter(url="r.example.com").exists())

    def test_mcp_create(self) -> None:
        """add_registry answers as REST; refused for a lab user and a read token."""
        result = self.mcp("root").tool("add_registry", name="Arolo", url="registry.example.com")
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual(data["auth"], "anonymous")
        self.assertFalse(data["has_secret"])
        refused = self.mcp().tool("add_registry", name="X", url="x.example.com")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "admin_only")
        read = self.root_read_mcp().tool("add_registry", name="X", url="x.example.com")
        self.assertEqual(read["structuredContent"]["error"]["code"], "read_only_token")


class RegistryChangeTests(RegistryApiCase):
    """``PATCH``, ``DELETE /images/registries/<id>``, ``/test`` and their tools."""

    def test_update_keeps_the_secret(self) -> None:
        """A field left out keeps its value, the secret too; a new URL asks for it again."""
        data = self.declare(auth="token", username="ci", secret=SECRET)
        path = f"images/registries/{data['id']}"
        response = self.api("root").patch(path, {"name": "Arolo CI"})
        self.assertEqual(response.status_code, 200, response.content)
        registry = Registry.objects.get(pk=data["id"])
        self.assertEqual((registry.name, registry.auth), ("Arolo CI", "token"))
        self.assertEqual(registry.get_secret(), SECRET)
        moved = self.api("root").patch(path, {"url": "other.example.com"})
        self.assertEqual(moved.status_code, 422)
        self.assertIn("secret", moved.json()["error"]["details"]["fields"])
        registry.refresh_from_db()
        self.assertEqual(registry.url, "registry.example.com")
        self.assertEqual(self.api("root").patch(path, {}).status_code, 400)
        self.assertEqual(self.root_read().patch(path, {"name": "x"}).status_code, 403)
        self.assertEqual(self.api().patch(path, {"name": "x"}).status_code, 403)

    def test_mcp_update(self) -> None:
        """set_registry answers what PATCH answers (but the test time)."""
        data = self.declare()
        result = self.mcp("root").tool("set_registry", registry_id=data["id"], name="Renamed")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["name"], "Renamed")
        read = self.api("root").get(f"images/registries/{data['id']}").json()
        self.assertEqual(set(result["structuredContent"]) - {"test"}, set(read))

    def test_test(self) -> None:
        """Test records the result; a failing registry says why."""
        data = self.declare()
        path = f"images/registries/{data['id']}/test"
        down = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")))
        with mock.patch.object(client, "TRANSPORT", down):
            response = self.api("root").post(path)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["test"]["ok"])
        self.assertIn("Cannot connect", response.json()["last_test"]["message"])
        ok = self.mcp("root").tool("test_registry", registry_id=data["id"])
        self.assertTrue(ok["structuredContent"]["test"]["ok"], ok)
        self.assertEqual(self.root_read().post(path).status_code, 403)
        self.assertEqual(self.api().post(path).status_code, 403)

    def test_delete(self) -> None:
        """The registry goes, its images stay without it; refused for others."""
        data = self.declare()
        registry = Registry.objects.get(pk=data["id"])
        image = Image.objects.create(
            repository="registry.example.com/tool",
            tag="1",
            registry=registry,
            status=Image.Status.READY,
        )
        path = f"images/registries/{registry.pk}"
        self.assertEqual(self.api().delete(path).status_code, 403)
        self.assertEqual(self.root_read().delete(path).status_code, 403)
        result = self.mcp("root").tool("delete_registry", registry_id=registry.pk)
        self.assertEqual(result["structuredContent"], {"deleted": "Arolo"})
        image.refresh_from_db()
        self.assertIsNone(image.registry_id)
        self.assertEqual(self.api("root").delete(path).status_code, 404)

    def test_tool_annotations(self) -> None:
        """Delete is destructive; browsing and reads are read-only."""
        tools = {
            tool["name"]: tool["annotations"]
            for tool in self.mcp("root").rpc("tools/list").json()["result"]["tools"]
        }
        self.assertTrue(tools["delete_registry"]["destructiveHint"])
        for name in ("add_registry", "set_registry", "test_registry"):
            self.assertFalse(tools[name]["readOnlyHint"], name)
        for name in (
            "list_registries",
            "get_registry",
            "list_registry_repositories",
            "list_registry_tags",
        ):
            self.assertTrue(tools[name]["readOnlyHint"], name)


class RegistryBrowseTests(RegistryApiCase):
    """``GET /images/registries/<id>/repositories`` and ``/tags``, and their tools."""

    def test_repositories(self) -> None:
        """A folder prefix lists its images; a read token may browse; a lab user may not."""
        data = self.declare()
        path = f"images/registries/{data['id']}/repositories"
        response = self.root_read().get(path, q="netos/")
        self.assertEqual(response.status_code, 200, response.content)
        names = [row["name"] for row in response.json()["results"]]
        self.assertEqual(names, ["netos/ceos", "netos/crpd"])
        top = self.api("root").get(path).json()
        self.assertEqual(top["folders"], ["netos/"])
        self.assertEqual([row["name"] for row in top["results"]], ["tool"])
        tool = self.mcp("root").tool(
            "list_registry_repositories", registry_id=data["id"], q="netos/"
        )
        self.assertEqual(tool["structuredContent"], response.json())
        self.assertEqual(self.api().get(path).status_code, 403)

    def test_tags(self) -> None:
        """Newest first, the default tag and what the library holds; a repository is needed."""
        data = self.declare()
        Image.objects.create(
            repository="registry.example.com/netos/ceos",
            tag="4.32.0F",
            registry=Registry.objects.get(pk=data["id"]),
            status=Image.Status.READY,
        )
        path = f"images/registries/{data['id']}/tags"
        response = self.api("root").get(path, repository="netos/ceos")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["results"], ["latest", "4.33.1F", "4.32.0F"])
        self.assertEqual(body["default"], "latest")
        self.assertEqual(body["in_library"], ["4.32.0F"])
        missing = self.mcp("root").tool(
            "list_registry_tags", registry_id=data["id"], repository="netos/none"
        )
        self.assertEqual(missing["structuredContent"]["results"], [])
        self.assertTrue(missing["structuredContent"]["message"])
        self.assertEqual(self.api("root").get(path).status_code, 400)
        unknown = self.api("root").get("images/registries/999999/tags", repository="x")
        self.assertEqual(unknown.status_code, 404)
