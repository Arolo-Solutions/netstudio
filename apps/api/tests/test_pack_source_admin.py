"""Git sources of packs: add and change one in REST and MCP, on ``PackSourceCrud``, the service
of the source dialog. The repositories are local (``file://``); a remote one is never reached:
its read is mocked."""

from unittest import mock

from apps.accounts.roles import Role
from apps.api.models import ApiToken
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.models import PackSource
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_pack_git import GitCase
from apps.gitsync.services.errors import GitError

TOKEN = "glpat-very-secret-token"


class SourceApiCase(GitCase):
    """A local repository with two packs, an administrator and a lab user with tokens."""

    def setUp(self) -> None:
        """Commit two packs; create the users and their tokens."""
        super().setUp()
        self.repo.pack("a", "Alpha")
        self.repo.pack("b", "Beta")
        self.repo.commit(tag="v1")
        self.root = make_user("root", Role.ADMINISTRATOR)
        self.lab_user = make_user("lab", Role.LAB_USER)
        self.root_token = make_token(self.root)
        self.root_reader = make_token(self.root, ApiToken.Scope.READ, name="read")
        self.lab_token = make_token(self.lab_user)

    def api(self, token=None) -> ApiClient:
        """A REST client, the administrator's write token by default."""
        return ApiClient(token or self.root_token)

    def mcp(self, token=None) -> McpClient:
        """An MCP client, the administrator's write token by default."""
        return McpClient(token or self.root_token)


class SourceCreateTests(SourceApiCase):
    """``POST /pack-sources`` and ``add_pack_source``."""

    def test_create_reads_the_source(self) -> None:
        """A public source is read at once: a pack per folder."""
        response = self.api().post(
            "pack-sources", {"name": "mine", "url": self.repo.url, "auth": "none"}
        )
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data["default_ref"], "main")
        self.assertEqual(sorted(data["read"]["added"]), ["Alpha", "Beta"])
        self.assertEqual(data["read"]["tags"], ["v1"])
        self.assertEqual(data["packs"], 2)
        self.assertFalse(data["key_generated"])
        self.assertEqual(self.api().get(f"pack-sources/{data['id']}").json()["packs"], 2)

    def test_create_with_token_never_returns_it(self) -> None:
        """An HTTPS token is stored and never returned; a repository not reachable is said."""
        with mock.patch(
            "apps.catalog.services.crud.pack_git.list_refs", side_effect=GitError("unreachable")
        ):
            response = self.api().post(
                "pack-sources",
                {
                    "name": "private",
                    "url": "https://git.example.com/g/packs.git",
                    "username": "deploy",
                    "token": TOKEN,
                },
            )
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        source = PackSource.objects.get(pk=data["id"])
        self.assertEqual(source.get_secret(), TOKEN)
        self.assertTrue(data["has_token"])
        self.assertIn("unreachable", data["read_error"])
        reads = [
            response.content.decode(),
            self.api().get("pack-sources").content.decode(),
            self.api().get(f"pack-sources/{source.pk}").content.decode(),
            str(self.mcp().tool("list_pack_sources")),
            str(self.mcp().tool("get_pack_source", source_id=source.pk)),
            str(self.mcp().tool("pack_source", action="list")),
        ]
        for read in reads:
            self.assertNotIn(TOKEN, read)
            self.assertNotIn(source.secret_encrypted, read)

    def test_ssh_source_gets_its_key(self) -> None:
        """A new SSH source gets a key pair: the public key is returned, the private one never;
        it is not read before the key is on the repository."""
        result = self.mcp().tool(
            "add_pack_source", name="ssh", url="git@git.example.com:g/packs.git", auth="ssh_key"
        )
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertTrue(data["key_generated"])
        self.assertTrue(data["ssh_public_key"].startswith("ssh-ed25519 "))
        self.assertIsNone(data["read"])
        source = PackSource.objects.get(pk=data["id"])
        self.assertNotIn("PRIVATE KEY", str(result))
        self.assertTrue(source.get_secret().startswith("-----BEGIN OPENSSH PRIVATE KEY"))

    def test_create_refused(self) -> None:
        """A lab user, a read token, a URL that does not fit the authentication (422), an
        unknown field (400): nothing is added."""
        body = {"name": "x", "url": self.repo.url, "auth": "none"}
        refused = self.api(self.lab_token).post("pack-sources", body)
        self.assertEqual(refused.json()["error"]["code"], "admin_only")
        read = self.mcp(self.root_reader).tool("add_pack_source", **body)
        self.assertEqual(read["structuredContent"]["error"]["code"], "read_only_token")
        invalid = self.api().post(
            "pack-sources", {"name": "x", "url": self.repo.url, "auth": "ssh_key"}
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertIn("url", invalid.json()["error"]["details"]["fields"])
        unknown = self.api().post("pack-sources", {**body, "secret_encrypted": "x"})
        self.assertEqual(unknown.status_code, 400)
        self.assertFalse(PackSource.objects.exclude(name="NetStudio packs").exists())


class SourceChangeTests(SourceApiCase):
    """``PATCH /pack-sources/<id>`` and ``set_pack_source``."""

    def test_update_keeps_the_token(self) -> None:
        """A field left out keeps its value, the token too; a new URL asks for it again."""
        source = PackSource(
            name="private", url="https://git.example.com/g/p.git", username="deploy"
        )
        source.set_secret(TOKEN)
        source.save()
        path = f"pack-sources/{source.pk}"
        with mock.patch(
            "apps.catalog.services.crud.pack_git.list_refs", side_effect=GitError("unreachable")
        ):
            response = self.api().patch(path, {"name": "renamed"})
            moved = self.mcp().tool(
                "set_pack_source", source_id=source.pk, url="https://other.example.com/p.git"
            )
        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertEqual((source.name, source.username), ("renamed", "deploy"))
        self.assertEqual(source.get_secret(), TOKEN)
        self.assertEqual(moved["structuredContent"]["error"]["code"], "invalid")
        self.assertIn("token", moved["structuredContent"]["error"]["details"]["fields"])
        self.assertEqual(self.api().patch(path, {}).status_code, 400)
        self.assertEqual(self.api(self.root_reader).patch(path, {"name": "x"}).status_code, 403)
        self.assertEqual(self.api(self.lab_token).patch(path, {"name": "x"}).status_code, 403)

    def test_update_reads_again(self) -> None:
        """A change of branch reads the source again; MCP answers as REST."""
        source = PackSource.objects.create(
            name="s", url=self.repo.url, auth=PackSource.Auth.NONE, default_ref="main"
        )
        result = self.mcp().tool("set_pack_source", source_id=source.pk, default_ref="main")
        self.assertFalse(result["isError"], result)
        self.assertEqual(sorted(result["structuredContent"]["read"]["added"]), ["Alpha", "Beta"])
        rest = self.api().get(f"pack-sources/{source.pk}").json()
        self.assertEqual(
            set(rest) | {"read", "read_error", "key_generated"}, set(result["structuredContent"])
        )
        self.assertEqual(self.api().get("pack-sources/999999").status_code, 404)

    def test_tool_annotations(self) -> None:
        """Reads are read-only; a change, which may remove packs, is destructive."""
        tools = {
            tool["name"]: tool["annotations"]
            for tool in self.mcp().rpc("tools/list").json()["result"]["tools"]
        }
        self.assertTrue(tools["list_pack_sources"]["readOnlyHint"])
        self.assertTrue(tools["get_pack_source"]["readOnlyHint"])
        self.assertFalse(tools["add_pack_source"]["readOnlyHint"])
        self.assertTrue(tools["set_pack_source"]["destructiveHint"])
