"""The row actions of the image Library in REST and MCP, on ``ImageCrud``, the service of the
Images page: read one image, set its vendor and OS, delete it, check it for an update, pull it
again; and the pull answers with the operation to wait on."""

from unittest import mock

import httpx

from apps.api.models import ApiToken
from apps.api.tests.fixtures import ApiFixture
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.images.services import registry as client
from apps.catalog.models import Image
from apps.catalog.tests.images.factories import make_image, make_registry
from apps.operations.models import Operation

OLD = "sha256:" + "1" * 64
NEW = "sha256:" + "2" * 64


def manifest(digest: str) -> httpx.MockTransport:
    """A registry whose every tag has the manifest ``digest``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "/manifests/" in request.url.path:
            return httpx.Response(200, headers={"Docker-Content-Digest": digest})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class LibraryCase(ApiFixture):
    """The fixture, the administrator's read token, a private registry and a free image."""

    def setUp(self) -> None:
        """Add a registry and an image nothing uses."""
        super().setUp()
        self.root_reader = make_token(self.root, ApiToken.Scope.READ, name="root-read")
        self.registry = make_registry("Arolo", "registry.example.com")
        self.free = make_image(
            "registry.example.com/tool", "1.0", registry=self.registry, manifest_digest=OLD
        )
        self.used = Image.objects.get(reference=self.lab.nodes.first().image_reference)

    def root_read(self) -> ApiClient:
        """The administrator's read token."""
        return ApiClient(self.root_reader)

    def root_read_mcp(self) -> McpClient:
        """The administrator's read token, on MCP."""
        return McpClient(self.root_reader)


class ImageGetTests(LibraryCase):
    """``GET /images/<id>`` and ``get_image``."""

    def test_get(self) -> None:
        """Who uses the image, where it is, and why it cannot be deleted."""
        response = self.root_read().get(f"images/{self.used.pk}")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["reference"], self.used.reference)
        self.assertIn(self.lab.name, [lab["name"] for lab in data["labs"]])
        self.assertTrue(data["templates"])
        self.assertEqual(data["present_on"], [self.host.name])
        self.assertTrue(data["delete_refused"])
        self.assertEqual(data["hosts"][0]["name"], self.host.name)
        self.assertTrue(data["hosts"][0]["present"])
        self.assertIn("vendor", data["platform"])
        tool = self.mcp("root").tool("get_image", image_id=self.used.pk)
        self.assertEqual(tool["structuredContent"], data)

    def test_get_refused(self) -> None:
        """A lab user is refused; an unknown id is 404."""
        refused = self.api().get(f"images/{self.used.pk}")
        self.assertEqual(refused.json()["error"]["code"], "admin_only")
        self.assertEqual(self.api("root").get("images/999999").status_code, 404)


class ImagePlatformTests(LibraryCase):
    """``PATCH /images/<id>`` and ``set_image_platform``."""

    def test_set(self) -> None:
        """A field left out keeps its value; an empty one clears it."""
        path = f"images/{self.free.pk}"
        response = self.api("root").patch(path, {"vendor": "Arolo", "os_model": "Tool"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["platform"]["vendor"], "Arolo")
        kept = self.mcp("root").tool("set_image_platform", image_id=self.free.pk, vendor="")
        self.assertFalse(kept["isError"], kept)
        self.free.refresh_from_db()
        self.assertEqual((self.free.vendor, self.free.os_model), ("", "Tool"))

    def test_refused(self) -> None:
        """A read token, a lab user, an unknown field, a value too long, nothing to set."""
        path = f"images/{self.free.pk}"
        self.assertEqual(self.root_read().patch(path, {"vendor": "x"}).status_code, 403)
        self.assertEqual(self.api().patch(path, {"vendor": "x"}).status_code, 403)
        self.assertEqual(self.api("root").patch(path, {"tag": "2"}).status_code, 400)
        self.assertEqual(self.api("root").patch(path, {}).status_code, 400)
        long = self.api("root").patch(path, {"vendor": "x" * 101})
        self.assertEqual(long.status_code, 422)
        self.assertIn("vendor", long.json()["error"]["details"]["fields"])


class ImageDeleteTests(LibraryCase):
    """``DELETE /images/<id>`` and ``delete_image``."""

    def test_delete(self) -> None:
        """A free image is deleted; one a lab uses is refused with the reason."""
        refused = self.api("root").delete(f"images/{self.used.pk}")
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["error"]["code"], "refused")
        self.assertIn("Used by", refused.json()["error"]["message"])
        self.assertEqual(self.root_read().delete(f"images/{self.free.pk}").status_code, 403)
        self.assertEqual(self.api().delete(f"images/{self.free.pk}").status_code, 403)
        result = self.mcp("root").tool("delete_image", image_id=self.free.pk)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["deleted"], "registry.example.com/tool:1.0")
        self.assertFalse(Image.objects.filter(pk=self.free.pk).exists())
        self.assertTrue(Image.objects.filter(pk=self.used.pk).exists())

    def test_tool_annotations(self) -> None:
        """delete_image is destructive, get_image read-only, the others writes."""
        tools = {
            tool["name"]: tool["annotations"]
            for tool in self.mcp("root").rpc("tools/list").json()["result"]["tools"]
        }
        self.assertTrue(tools["delete_image"]["destructiveHint"])
        self.assertTrue(tools["get_image"]["readOnlyHint"])
        for name in ("set_image_platform", "check_image", "repull_image"):
            self.assertFalse(tools[name]["readOnlyHint"], name)


class ImageCheckRepullTests(LibraryCase):
    """``POST /images/<id>/check``, ``/repull`` and their tools; the pull answers."""

    def test_check(self) -> None:
        """A newer digest in the registry is recorded as an update; an upload is refused."""
        with mock.patch.object(client, "TRANSPORT", manifest(NEW)):
            response = self.api("root").post(f"images/{self.free.pk}/check")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])
        self.assertTrue(response.json()["update_available"])
        self.free.refresh_from_db()
        self.assertEqual(self.free.remote_digest, NEW)
        upload = make_image("mine", "1", source=Image.Source.UPLOAD)
        refused = self.mcp("root").tool("check_image", image_id=upload.pk)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "refused")
        read = self.root_read_mcp().tool("check_image", image_id=self.free.pk)
        self.assertEqual(read["structuredContent"]["error"]["code"], "read_only_token")

    def test_repull(self) -> None:
        """Pull again queues a new copy with its operation; a second one is busy."""
        response = self.api("root").post(f"images/{self.free.pk}/repull")
        self.assertEqual(response.status_code, 202, response.content)
        data = response.json()
        self.assertEqual(data["image"]["status"], "pulling")
        operation = Operation.objects.get(pk=data["operation"]["id"])
        self.assertEqual(operation.kind, Operation.Kind.IMAGE_PULL)
        busy = self.mcp("root").tool("repull_image", image_id=self.free.pk)
        self.assertEqual(busy["structuredContent"]["error"]["code"], "busy")
        self.assertEqual(self.api().post(f"images/{self.free.pk}/repull").status_code, 403)
        waited = self.mcp("root").tool("wait_operation", operation_id=operation.pk, timeout=0)
        self.assertFalse(waited["isError"], waited)

    def test_pull_returns_its_operation(self) -> None:
        """POST /images/pull gives the operation to wait on, as pull_image."""
        response = self.api("root").post(
            "images/pull", {"registry": self.registry.pk, "repository": "other", "tag": "2"}
        )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["operation"]["kind"], "image_pull")
        result = self.mcp("root").tool(
            "pull_image", registry=self.registry.pk, repository="third", tag="1"
        )
        self.assertEqual(result["structuredContent"]["operation"]["status"], "queued")
