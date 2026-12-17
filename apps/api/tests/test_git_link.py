"""The Git link of a lab in REST and MCP, on the service of the Settings panel: read it, link,
change, test, new key, accept the server key, unlink."""

from apps.api.tests.fixtures import ApiFixture
from apps.gitsync.models import GitRemote
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin, link

SSH_URL = "ssh://git@git.example.com:223/network/labs.git"
KEY_LINE = (
    "[git.example.com]:223 ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)
NEW_KEY_LINE = KEY_LINE.replace("GKJl", "GKJm")
HTTPS = {
    "url": "https://git.example.com/network/labs.git",
    "auth": "https_token",
    "username": "oauth2",
    "token": "glpat-SECRET-123",
}


class GitLinkTests(GitTestMixin, ApiFixture):
    """``/labs/<id>/git/link`` and its tools."""

    def setUp(self) -> None:
        """A bare repository to link to."""
        super().setUp()
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.path = self.lab_path("/git/link")

    def test_add_https_token_is_write_only(self) -> None:
        """Write access links with a token; no read returns it, has_token says it is there."""
        response = self.api("carol").post(self.path, HTTPS)
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual((data["linked"], data["has_token"]), (True, True))
        self.assertEqual((data["branch"], data["folder"]), ("main", self.lab.name))
        remote = GitRemote.objects.get(lab=self.lab)
        self.assertEqual(remote.get_secret(), "glpat-SECRET-123")
        for read in (
            response,
            self.api("bob").get(self.path),
            self.api("bob").get(self.lab_path("/git")),
        ):
            self.assertNotIn("glpat-SECRET-123", read.content.decode())
        tool = self.mcp("bob").tool("get_git_link", lab_id=self.lab.pk)
        self.assertEqual(tool["structuredContent"], self.api("bob").get(self.path).json())
        again = self.api().post(self.path, HTTPS)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["error"]["code"], "linked")

    def test_add_ssh_returns_the_public_key_only(self) -> None:
        """An SSH link gets a key pair: the public key is returned, never the private one."""
        result = self.mcp().tool("add_git_link", lab_id=self.lab.pk, url=SSH_URL)
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        remote = GitRemote.objects.get(lab=self.lab)
        self.assertEqual(data["ssh_public_key"], remote.ssh_public_key)
        self.assertTrue(data["ssh_public_key"].startswith("ssh-ed25519 "))
        self.assertNotIn("PRIVATE KEY", str(data))
        renewed = self.api().post(self.lab_path("/git/key"))
        self.assertEqual(renewed.status_code, 200, renewed.content)
        self.assertNotEqual(renewed.json()["ssh_public_key"], data["ssh_public_key"])
        self.assertNotIn("PRIVATE KEY", renewed.content.decode())

    def test_refused(self) -> None:
        """A reader, a read token and a stranger are refused; nothing is linked."""
        body = {"url": self.repo.url, "auth": "none"}
        reader = self.api("bob").post(self.path, body)
        self.assertEqual(reader.status_code, 403)
        self.assertEqual(self.api("reader").post(self.path, body).status_code, 403)
        self.assertEqual(self.api("sam").get(self.path).status_code, 404)
        tool = self.mcp("bob").tool("add_git_link", lab_id=self.lab.pk, url=self.repo.url)
        self.assertTrue(tool["isError"])
        read_token = self.mcp("reader").tool("remove_git_link", lab_id=self.lab.pk)
        self.assertEqual(read_token["structuredContent"]["error"]["code"], "read_only_token")
        self.assertFalse(GitRemote.objects.filter(lab=self.lab).exists())

    def test_invalid(self) -> None:
        """The checks of the panel, per field (422); unknown fields and bad types (400)."""
        response = self.api().post(self.path, {"url": SSH_URL, "auth": "https_token"})
        self.assertEqual(response.status_code, 422, response.content)
        fields = response.json()["error"]["details"]["fields"]
        self.assertIn("url", fields)
        self.assertIn("token", fields)
        bad_folder = self.api().post(self.path, {"url": self.repo.url, "folder": "../x"})
        self.assertIn("folder", bad_folder.json()["error"]["details"]["fields"])
        self.assertEqual(self.api().post(self.path, {"url": 1}).status_code, 400)
        self.assertEqual(self.api().post(self.path, {"url": "x", "secret": "y"}).status_code, 400)
        self.assertFalse(GitRemote.objects.filter(lab=self.lab).exists())
        not_linked = self.api().patch(self.path, {"branch": "x"})
        self.assertEqual(not_linked.json()["error"]["code"], "not_linked")

    def test_change_keeps_what_is_left_out(self) -> None:
        """PATCH changes the fields given; the stored token stays while the URL stays."""
        self.api().post(self.path, HTTPS)
        response = self.api().patch(self.path, {"branch": "labs"})
        self.assertEqual(response.status_code, 200, response.content)
        remote = GitRemote.objects.get(lab=self.lab)
        self.assertEqual((remote.branch, remote.get_secret()), ("labs", "glpat-SECRET-123"))
        moved = self.mcp().tool(
            "set_git_link", lab_id=self.lab.pk, url="https://other.example.com/x.git"
        )
        self.assertEqual(moved["structuredContent"]["error"]["code"], "invalid")
        self.assertIn("token", moved["structuredContent"]["error"]["details"]["fields"])

    def test_test_and_unlink(self) -> None:
        """Test the connection to a local repository, then unlink it."""
        link(self.lab, self.repo.url)
        self.assertEqual(self.api("bob").post(self.lab_path("/git/test")).status_code, 403)
        result = self.mcp().tool("test_git_link", lab_id=self.lab.pk)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["ok"], True)
        self.assertEqual(result["structuredContent"]["can_push"], True)
        self.assertEqual(self.api().get(self.path).json()["connection"], "write")
        self.assertEqual(self.api("bob").delete(self.path).status_code, 403)
        response = self.api().delete(self.path)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(GitRemote.objects.filter(lab=self.lab).exists())
        self.assertEqual(self.api().get(self.path).json(), {"linked": False})
        self.assertEqual(self.api().delete(self.path).status_code, 409)

    def test_accept_host_key(self) -> None:
        """The pending key is accepted with its fingerprint only."""
        remote = link(
            self.lab, SSH_URL, auth="ssh_key", host_key=KEY_LINE, host_key_pending=NEW_KEY_LINE
        )
        pending = self.api("bob").get(self.path).json()["host_key_pending"]
        self.assertTrue(pending["fingerprint"].startswith("SHA256:"))
        accept = self.lab_path("/git/host-key/accept")
        self.assertEqual(self.api().post(accept, {}).status_code, 400)
        wrong = self.api().post(accept, {"fingerprint": "SHA256:other"})
        self.assertEqual(wrong.json()["error"]["code"], "fingerprint_mismatch")
        self.assertEqual(self.api("reader").post(accept, pending).status_code, 403)
        result = self.mcp().tool(
            "accept_git_host_key", lab_id=self.lab.pk, fingerprint=pending["fingerprint"]
        )
        self.assertFalse(result["isError"], result)
        self.assertIsNone(result["structuredContent"]["host_key_pending"])
        remote.refresh_from_db()
        self.assertEqual((remote.host_key, remote.host_key_pending), (NEW_KEY_LINE, ""))
        none_left = self.api().post(accept, pending)
        self.assertEqual(none_left.json()["error"]["code"], "refused")
