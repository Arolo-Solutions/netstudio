"""Build sources and image builds in REST and MCP, on ``BuildSourceCrud`` and ``BuildCrud``, the
services of the Builds tab. The vrnetlab repository is a local bare one; no build runs on a
host (the export of the recipe is not queued)."""

from unittest import mock

from django.test import TestCase

from apps.accounts.roles import Role
from apps.api.models import ApiToken
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.models import BuildSource, ImageBuild, ImageUpload
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.images.test_build import TARGET, BuildTestMixin
from apps.operations.models import Operation

TOKEN = "glpat-build-source-secret"


class BuildApiCase(BuildTestMixin, TestCase):
    """The scanned source and the online build host of the mixin, with tokens."""

    def setUp(self) -> None:
        """Tokens of the administrator (write, read) and of a lab user."""
        super().setUp()
        self.root_token = make_token(self.admin)
        self.root_reader = make_token(self.admin, ApiToken.Scope.READ, name="read")
        self.lab_token = make_token(make_user("lab", Role.LAB_USER))
        patcher = mock.patch("apps.catalog.images.tasks.prepare_build.delay")
        patcher.start()
        self.addCleanup(patcher.stop)

    def api(self, token=None) -> ApiClient:
        """A REST client, the administrator's write token by default."""
        return ApiClient(token or self.root_token)

    def mcp(self, token=None) -> McpClient:
        """An MCP client, the administrator's write token by default."""
        return McpClient(token or self.root_token)


class BuildSourceTests(BuildApiCase):
    """``/images/build-sources`` and their tools."""

    def test_list_and_recipes(self) -> None:
        """The scanned source with its recipes; a read token reads, a lab user does not."""
        response = ApiClient(self.root_reader).get("images/build-sources")
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()["results"][0]
        self.assertEqual((row["name"], row["recipes"]), ("vrnetlab", 2))
        recipes = self.mcp().tool("list_build_recipes", source_id=self.source.pk)
        paths = [r["path"] for r in recipes["structuredContent"]["results"]]
        self.assertEqual(paths, ["fortinet/fortigate", "paloalto/pan"])
        self.assertEqual(self.api(self.lab_token).get("images/build-sources").status_code, 403)

    def test_create_scan_and_token(self) -> None:
        """A source is added with the dialog's checks and scanned when asked; an HTTPS token
        is stored and never returned."""
        response = self.api().post(
            "images/build-sources",
            {"name": "fork", "url": self.repo.url, "ref": "arolo/patched", "scan": True},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["scanned"], ["fortinet/fortigate", "paloalto/pan"])
        with mock.patch(
            "apps.catalog.images.services.build_crud.build_sources.scan_source"
        ) as scan:
            scan.return_value = []
            private = self.api().post(
                "images/build-sources",
                {
                    "name": "private",
                    "url": "https://git.example.com/lab/vrnetlab.git",
                    "auth": "https_token",
                    "username": "deploy",
                    "token": TOKEN,
                    "scan": True,
                },
            )
        self.assertEqual(private.status_code, 201, private.content)
        source = BuildSource.objects.get(name="private")
        self.assertEqual(source.get_secret(), TOKEN)
        self.assertTrue(private.json()["has_token"])
        for read in (
            private.content.decode(),
            self.api().get("images/build-sources").content.decode(),
            self.api().get(f"images/build-sources/{source.pk}").content.decode(),
            str(self.mcp().tool("list_build_sources")),
        ):
            self.assertNotIn(TOKEN, read)
            self.assertNotIn(source.secret_encrypted, read)

    def test_ssh_source_gets_its_key(self) -> None:
        """A new SSH source answers its public key, never the private one."""
        result = self.mcp().tool(
            "add_build_source", name="ssh", url="git@git.example.com:lab/v.git", auth="ssh_key"
        )
        self.assertFalse(result["isError"], result)
        self.assertTrue(result["structuredContent"]["key_generated"])
        self.assertTrue(result["structuredContent"]["ssh_public_key"].startswith("ssh-"))
        self.assertNotIn("PRIVATE KEY", str(result))

    def test_create_refused(self) -> None:
        """A lab user, a read token, an SSH key on an HTTPS URL (422), an unknown field."""
        body = {"name": "x", "url": self.repo.url}
        self.assertEqual(
            self.api(self.lab_token).post("images/build-sources", body).status_code, 403
        )
        read = self.mcp(self.root_reader).tool("add_build_source", **body)
        self.assertEqual(read["structuredContent"]["error"]["code"], "read_only_token")
        bad = self.api().post(
            "images/build-sources",
            {"name": "x", "url": "https://git.example.com/v.git", "auth": "ssh_key"},
        )
        self.assertEqual(bad.status_code, 422)
        self.assertIn("url", bad.json()["error"]["details"]["fields"])
        unknown = self.api().post("images/build-sources", {**body, "commit": "x"})
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(BuildSource.objects.count(), 1)

    def test_update_scan_delete(self) -> None:
        """A field left out keeps its value; scan; a source with a running build is kept."""
        path = f"images/build-sources/{self.source.pk}"
        response = self.api().patch(path, {"name": "upstream"})
        self.assertEqual(response.status_code, 200, response.content)
        self.source.refresh_from_db()
        self.assertEqual((self.source.name, self.source.ref), ("upstream", "arolo/patched"))
        scanned = self.mcp().tool("scan_build_source", source_id=self.source.pk)
        self.assertEqual(scanned["structuredContent"]["recipes"], 2)
        self.start()
        refused = self.mcp().tool("delete_build_source", source_id=self.source.pk)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "refused")
        ImageBuild.objects.update(status=ImageBuild.Status.FAILED)
        self.assertEqual(ApiClient(self.root_reader).delete(path).status_code, 403)
        deleted = self.api().delete(path)
        self.assertEqual(deleted.json(), {"deleted": "upstream"})
        self.assertFalse(BuildSource.objects.exists())


class BuildTests(BuildApiCase):
    """``/images/builds`` and their tools."""

    def body(self, **extra) -> dict:
        """A FortiGate build of a fresh vendor file on the build host."""
        return {
            "source": self.source.pk,
            "recipe": "fortinet/fortigate",
            "vendor_upload": self.vendor_file().pk,
            "version": "7.6.7",
            "host": self.host.pk,
            **extra,
        }

    def test_start_follow_cancel(self) -> None:
        """The dialog's proposed names fill the gaps; the build is followed by its operation
        and cancelled; a second cancel is refused."""
        vendors = self.mcp().tool("list_vendor_files")["structuredContent"]["results"]
        self.assertEqual(vendors, [])
        response = self.api().post("images/builds", self.body(keep_vendor_file=True))
        self.assertEqual(response.status_code, 202, response.content)
        build = response.json()["build"]
        self.assertEqual(build["target_reference"], TARGET)
        self.assertEqual(build["disk_filename"], "fortios-v7.6.7.qcow2")
        self.assertTrue(build["keep_vendor_file"])
        operation = Operation.objects.get(pk=response.json()["operation"]["id"])
        self.assertEqual(operation.kind, Operation.Kind.IMAGE_BUILD)
        listed = self.mcp().tool("list_builds")["structuredContent"]
        self.assertEqual(listed["results"][0]["id"], build["id"])
        self.assertEqual(listed, ApiClient(self.root_reader).get("images/builds").json())
        self.assertEqual(
            self.api(self.lab_token).post(f"images/builds/{build['id']}/cancel").status_code, 403
        )
        cancelled = self.mcp().tool("cancel_build", build_id=build["id"])
        self.assertEqual(cancelled["structuredContent"]["status"], "failed")
        self.assertEqual(cancelled["structuredContent"]["operation"]["status"], "cancelled")
        again = self.api().post(f"images/builds/{build['id']}/cancel")
        self.assertEqual(again.json()["error"]["code"], "refused")

    def test_delete_vendor_file(self) -> None:
        """A vendor file a running build uses is kept (409); then it goes, the build keeps its
        name; a read token is refused, an unknown id is a 404."""
        response = self.api().post("images/builds", self.body(keep_vendor_file=True))
        upload_id = response.json()["build"]["vendor_file"]["id"]
        path = f"images/builds/vendor-files/{upload_id}"
        refused = self.mcp().tool("delete_vendor_file", upload_id=upload_id)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "refused")
        ImageBuild.objects.update(status=ImageBuild.Status.FAILED)
        self.assertEqual(ApiClient(self.root_reader).delete(path).status_code, 403)
        deleted = self.api().delete(path)
        self.assertEqual(deleted.json(), {"deleted": "FGT_VM64_KVM-v7.6.7.zip"}, deleted.content)
        self.assertFalse(ImageUpload.objects.filter(pk=upload_id).exists())
        self.assertEqual(ImageBuild.objects.get().vendor_filename, "FGT_VM64_KVM-v7.6.7.zip")
        self.assertEqual(self.api().delete(path).status_code, 404)

    def test_start_refused(self) -> None:
        """A field refused by the dialog (422), a second build on the host (409), a read token
        and a lab user (403), an unknown field (400)."""
        bad = self.api().post("images/builds", self.body(version="bad version!"))
        self.assertEqual(bad.status_code, 422, bad.content)
        self.assertIn("version", bad.json()["error"]["details"]["fields"])
        self.assertEqual(self.api().post("images/builds", self.body()).status_code, 202)
        busy = self.mcp().tool("start_build", **self.body())
        self.assertEqual(busy["structuredContent"]["error"]["code"], "refused")
        self.assertIn("already running", busy["structuredContent"]["error"]["message"])
        read = self.mcp(self.root_reader).tool("start_build", **self.body())
        self.assertEqual(read["structuredContent"]["error"]["code"], "read_only_token")
        self.assertEqual(
            self.api(self.lab_token).post("images/builds", self.body()).status_code, 403
        )
        unknown = self.api().post("images/builds", self.body(confirm=True))
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(ImageBuild.objects.count(), 1)

    def test_tool_annotations(self) -> None:
        """Delete and cancel are destructive; reads are read-only."""
        tools = {
            tool["name"]: tool["annotations"]
            for tool in self.mcp().rpc("tools/list").json()["result"]["tools"]
        }
        for name in ("delete_build_source", "cancel_build", "delete_vendor_file"):
            self.assertTrue(tools[name]["destructiveHint"], name)
        for name in (
            "list_build_sources",
            "get_build_source",
            "list_build_source_refs",
            "list_build_recipes",
            "list_vendor_files",
            "list_builds",
            "get_build",
        ):
            self.assertTrue(tools[name]["readOnlyHint"], name)
        for name in ("add_build_source", "set_build_source", "scan_build_source", "start_build"):
            self.assertFalse(tools[name]["readOnlyHint"], name)
