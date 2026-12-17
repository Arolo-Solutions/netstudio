"""Git views of the lab page: both HTMX and
full-page paths, the permissions matrix, the Settings panel and the Configurations bar."""

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.gitsync.models import GitRemote
from apps.gitsync.services import connection
from apps.gitsync.services.workdir import has_workdir
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin, link, make_git_lab
from apps.labs.models import LabShare, NodeConfig
from apps.labs.services.configs import add_version
from apps.labs.tests.helpers import HTMX, make_user

SSH_URL = "ssh://git@git.example.com:223/network/labs.git"
KEY_LINE = (
    "[git.example.com]:223 ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


def toast(response) -> dict:
    """Return the ``notify`` detail of the ``HX-Trigger`` header."""
    return json.loads(response["HX-Trigger"])["notify"]


def triggers(response) -> dict:
    """Return the events of the ``HX-Trigger`` header."""
    return json.loads(response.get("HX-Trigger", "{}"))


class GitViewTests(GitTestMixin, TestCase):
    """Link settings, test, key, server key, unlink and status."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with routers, its owner, a reader and a stranger."""
        cls.lab = make_git_lab()
        cls.owner = cls.lab.owner
        cls.reader = make_user("thomas", Role.VIEWER)
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        cls.stranger = make_user("eve")

    def setUp(self) -> None:
        """Sign in as the owner; a bare repository with the lab folder."""
        self.client.force_login(self.owner)
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1\n"}, "first")

    def url(self, name: str) -> str:
        """Return the URL of the Git view ``name`` of the lab."""
        return reverse(f"gitsync:{name}", args=[self.lab.pk])

    def test_settings_tab_shows_empty_form(self) -> None:
        """Not linked: the panel offers the form with the defaults (branch main, lab folder)."""
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=settings")
        self.assertContains(response, 'id="git-panel"')
        self.assertContains(response, 'value="main"')
        self.assertContains(response, 'value="evpn-fabric"')
        self.assertNotContains(response, "Test connection")

    def test_link_ssh_generates_key(self) -> None:
        """Saving an SSH link generates the key and shows the public key (HTMX)."""
        data = {"url": SSH_URL, "branch": "main", "folder": "evpn-fabric", "auth": "ssh_key"}
        response = self.client.post(self.url("link"), data, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(toast(response)["message"], "Git repository saved")
        remote = GitRemote.objects.get(lab=self.lab)
        self.assertTrue(remote.ssh_public_key.startswith("ssh-ed25519 "))
        self.assertContains(response, remote.ssh_public_key)
        self.assertNotContains(response, "PRIVATE KEY")
        self.assertContains(response, "Test connection")

    def test_link_full_page(self) -> None:
        """Without HTMX: redirect to the Settings tab with a message."""
        data = {"url": self.repo.url, "branch": "main", "folder": "evpn-fabric", "auth": "none"}
        response = self.client.post(self.url("link"), data)
        self.assertRedirects(
            response,
            reverse("labs:detail", args=[self.lab.pk]) + "?tab=settings",
            fetch_redirect_response=False,
        )
        self.assertTrue(GitRemote.objects.filter(lab=self.lab, auth="none").exists())

    def test_link_invalid(self) -> None:
        """Invalid fields: 422, errors on their fields, nothing saved (both paths)."""
        data = {"url": "https://u:p@h/x.git", "branch": "a..b", "folder": "../x", "auth": "ssh_key"}
        response = self.client.post(self.url("link"), data, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "No user or token in the URL", status_code=422)
        self.assertContains(response, "Enter a branch name", status_code=422)
        self.assertContains(response, "Enter a folder inside the repository", status_code=422)
        response = self.client.post(self.url("link"), data)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "The Git repository was not saved", status_code=422)
        self.assertContains(response, 'class="tabs"', status_code=422)
        self.assertFalse(GitRemote.objects.filter(lab=self.lab).exists())

    def test_https_token_write_only(self) -> None:
        """The token is required, stored encrypted, never shown back; empty keeps it."""
        data = {
            "url": "https://git.example.com/network/labs.git",
            "branch": "main",
            "folder": "evpn-fabric",
            "auth": "https_token",
            "username": "oauth2",
        }
        response = self.client.post(self.url("link"), data, **HTMX)
        self.assertContains(response, "Required.", status_code=422)
        response = self.client.post(self.url("link"), {**data, "token": "glpat-XYZ"}, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "glpat-XYZ")
        remote = GitRemote.objects.get(lab=self.lab)
        self.assertEqual(remote.get_secret(), "glpat-XYZ")
        self.client.post(self.url("link"), {**data, "branch": "labs"}, **HTMX)
        remote.refresh_from_db()
        self.assertEqual((remote.branch, remote.get_secret()), ("labs", "glpat-XYZ"))
        moved = {**data, "url": "https://other.example.com/x.git"}
        response = self.client.post(self.url("link"), moved, **HTMX)
        self.assertContains(response, "Type it again when the URL changes.", status_code=422)

    def test_test_connection(self) -> None:
        """Test connection: toast with the result, badge in the panel."""
        link(self.lab, self.repo.url)
        response = self.client.post(self.url("test"), **HTMX)
        self.assertEqual(
            toast(response),
            {"status": "success", "message": "Connection OK: branch main found, write access"},
        )
        self.assertContains(response, "Connection OK · write access")
        response = self.client.post(self.url("test"))
        self.assertEqual(response.status_code, 302)

    def test_test_connection_failure(self) -> None:
        """A failed test is an error toast and the reason is kept."""
        link(self.lab, f"file://{self.repo.root}/missing.git")
        response = self.client.post(self.url("test"), **HTMX)
        self.assertEqual(toast(response)["status"], "error")
        self.assertContains(response, "Connection failed")

    def test_new_key(self) -> None:
        """New key replaces the public key."""
        self.client.post(
            self.url("link"),
            {"url": SSH_URL, "branch": "main", "folder": "evpn-fabric", "auth": "ssh_key"},
            **HTMX,
        )
        first = GitRemote.objects.get(lab=self.lab).ssh_public_key
        response = self.client.post(self.url("key"), **HTMX)
        self.assertIn("New key generated", toast(response)["message"])
        self.assertNotEqual(GitRemote.objects.get(lab=self.lab).ssh_public_key, first)

    def test_host_key_pending_and_accept(self) -> None:
        """A changed server key is shown with both fingerprints; accepting it clears it."""
        new_line = KEY_LINE.replace("GKJl", "GKJm")
        remote = link(
            self.lab, SSH_URL, auth="ssh_key", host_key=KEY_LINE, host_key_pending=new_line
        )
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=settings")
        self.assertContains(response, "The key of the Git server changed")
        self.assertContains(response, "Accept the new key")
        response = self.client.post(self.url("host-key-accept"), **HTMX)
        self.assertEqual(toast(response)["message"], "New server key accepted")
        remote.refresh_from_db()
        self.assertEqual((remote.host_key, remote.host_key_pending), (new_line, ""))

    def test_unreadable_host_key_not_accepted(self) -> None:
        """A changed key that could not be read: Accept shows it first, it is not kept blind."""
        remote = link(
            self.lab, SSH_URL, auth="ssh_key", host_key=KEY_LINE, host_key_pending="unknown"
        )
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=settings")
        self.assertContains(response, 'Key shown now: <span class="ns-mono">not readable')
        new_line = KEY_LINE.replace("GKJl", "GKJm")
        with mock.patch.object(connection, "scan_host_key", return_value=new_line):
            response = self.client.post(self.url("host-key-accept"), **HTMX)
        self.assertEqual(toast(response)["status"], "error")
        self.assertIn("check it, then accept it", toast(response)["message"])
        self.assertNotContains(response, "not readable")
        remote.refresh_from_db()
        self.assertEqual((remote.host_key, remote.host_key_pending), (KEY_LINE, new_line))

    def test_unlink(self) -> None:
        """Unlink removes the link, keeps the configurations."""
        node = self.lab.nodes.get(name="spine1")
        add_version(node, b"hostname spine1\n", NodeConfig.Origin.UPLOAD)
        link(self.lab, self.repo.url)
        response = self.client.post(self.url("unlink"), **HTMX)
        self.assertIn("Saved configurations are kept", toast(response)["message"])
        self.assertFalse(GitRemote.objects.filter(lab=self.lab).exists())
        self.assertEqual(NodeConfig.objects.filter(node=node).count(), 1)

    def test_configs_tab_bar_and_status(self) -> None:
        """Configurations tab: bar with auto fetch; status fetches and swaps the node badges."""
        node = self.lab.nodes.get(name="spine1")
        add_version(node, b"hostname spine1\n", NodeConfig.Origin.UPLOAD)
        remote = link(self.lab, self.repo.url)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs")
        self.assertContains(response, 'id="git-bar"')
        self.assertContains(response, "?fetch=1")
        self.assertContains(response, "Not checked yet")
        response = self.client.get(self.url("status") + "?fetch=1", **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "?fetch=1", msg_prefix="no fetch loop")
        self.assertContains(response, f'id="git-node-{node.pk}" hx-swap-oob="true"')
        self.assertContains(response, "In sync")
        self.assertContains(response, "<b>1</b><span>new commit in the repository<small>")
        self.assertIn("lab-git", triggers(response), "the fetch changed the counts: head redrawn")
        response = self.client.get(self.url("status") + "?fetch=1", **HTMX)
        self.assertNotIn("lab-git", triggers(response), "nothing changed: the head stays")
        remote.refresh_from_db()
        self.assertTrue(has_workdir(remote))
        self.assertIsNotNone(remote.last_fetch_at)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs")
        self.assertContains(response, "In sync")
        self.assertContains(response, "1 to pull")

    def test_check_now(self) -> None:
        """Check now fetches even right after a fetch, with a toast."""
        link(self.lab, self.repo.url)
        self.client.get(self.url("status") + "?fetch=1", **HTMX)
        self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1 v2\n"}, "second")
        response = self.client.get(self.url("status") + "?fetch=now", **HTMX)
        self.assertEqual(toast(response)["message"], "Repository checked: 2 new commits")
        self.assertIn("lab-git", triggers(response))
        response = self.client.get(self.url("status") + "?fetch=now", **HTMX)
        self.assertNotIn("lab-git", triggers(response))

    def test_status_failure_shown(self) -> None:
        """A failed fetch shows its reason in the bar."""
        link(self.lab, f"file://{self.repo.root}/missing.git")
        response = self.client.get(self.url("status") + "?fetch=1", **HTMX)
        self.assertContains(response, "The last check failed")
        self.assertContains(response, "Repository not found")

    def test_status_full_page_redirects(self) -> None:
        """Opened directly, the status goes to the Configurations tab."""
        link(self.lab, self.repo.url)
        response = self.client.get(self.url("status"))
        self.assertRedirects(
            response,
            reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs",
            fetch_redirect_response=False,
        )

    def test_reader(self) -> None:
        """A reader sees the status and the disabled form; every change is refused (403)."""
        link(self.lab, self.repo.url)
        self.client.force_login(self.reader)
        response = self.client.get(self.url("status") + "?fetch=now", **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Check now")
        self.assertNotIn("notify", triggers(response), "fetch=now is for writers only")
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=settings")
        self.assertContains(response, "<fieldset disabled>", html=False)
        for name in ("link", "test", "key", "host-key-accept", "unlink"):
            with self.subTest(name=name):
                self.assertEqual(self.client.post(self.url(name), **HTMX).status_code, 403)

    def test_stranger(self) -> None:
        """No access to the lab: 404 everywhere."""
        self.client.force_login(self.stranger)
        for name in ("link", "test", "key", "host-key-accept", "unlink", "status"):
            with self.subTest(name=name):
                self.assertEqual(self.client.post(self.url(name), **HTMX).status_code, 404)
        self.assertEqual(self.client.get(self.url("status"), **HTMX).status_code, 404)

    def test_anonymous(self) -> None:
        """Signed out: to the login page."""
        self.client.logout()
        response = self.client.get(self.url("status"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_get_goes_to_settings(self) -> None:
        """GET on an action goes to the Settings tab."""
        response = self.client.get(self.url("test"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].endswith("?tab=settings"))

    def test_ssh_first_test_keeps_server_key(self) -> None:
        """First SSH test: the server key is scanned and shown with its fingerprint."""
        self.client.post(
            self.url("link"),
            {"url": SSH_URL, "branch": "main", "folder": "evpn-fabric", "auth": "ssh_key"},
            **HTMX,
        )
        with (
            mock.patch.object(connection, "scan_host_key", return_value=KEY_LINE),
            mock.patch.object(connection, "run_git", side_effect=connection.GitError("refused")),
        ):
            response = self.client.post(self.url("test"), **HTMX)
        self.assertContains(response, "SHA256:")
        self.assertContains(response, "ED25519, kept on")
