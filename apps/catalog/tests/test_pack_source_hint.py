"""The hint under "Authentication" of the pack source form, computed by the server."""

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.services.pack_sources import AuthHint, RepoWeb, auth_hint, repo_web
from apps.catalog.tests.images.factories import make_user

URL = reverse("packs:source-auth-hint")
GITLAB = "https://git.example.com/group/repo"


class RepoWebTests(SimpleTestCase):
    """The repository page read from each form of clone URL."""

    def test_url_forms(self) -> None:
        """HTTPS, ssh:// and scp-like URLs give the host and path, without port, user, .git."""
        cases = {
            "https://git.example.com/group/repo.git": ("git.example.com", "group/repo"),
            "http://git.example.com:8080/group/sub/repo/": ("git.example.com", "group/sub/repo"),
            "ssh://git@git.example.com:223/group/repo.git": ("git.example.com", "group/repo"),
            "git@github.com:me/repo.git": ("github.com", "me/repo"),
            "  git.example.com:group/repo  ": ("git.example.com", "group/repo"),
        }
        for url, (host, path) in cases.items():
            with self.subTest(url=url):
                self.assertEqual(repo_web(url), RepoWeb(host, path))
        self.assertEqual(repo_web("git@github.com:me/repo.git").web, "https://github.com/me/repo")

    def test_not_a_repository(self) -> None:
        """Text, an empty path or an absolute scp path gives nothing."""
        for url in ("", "repo", "https://git.example.com/", "host:/abs/path", "ftp://x/y"):
            with self.subTest(url=url):
                self.assertIsNone(repo_web(url))


class AuthHintTests(SimpleTestCase):
    """Which sentence and which settings page for each authentication."""

    def test_gitlab(self) -> None:
        """GitLab: the deploy token page for HTTPS, the deploy key page for SSH."""
        self.assertEqual(
            auth_hint(GITLAB + ".git", "https_token"),
            AuthHint("token", GITLAB + "/-/settings/repository#js-deploy-tokens"),
        )
        self.assertEqual(
            auth_hint("git@git.example.com:group/repo.git", "ssh_key"),
            AuthHint("ssh", GITLAB + "/-/settings/repository#js-deploy-keys-settings"),
        )

    def test_github(self) -> None:
        """GitHub has no deploy token: no link for HTTPS; its own deploy key page for SSH."""
        self.assertEqual(auth_hint("https://github.com/me/repo", "https_token"), AuthHint("token"))
        self.assertEqual(
            auth_hint("git@github.com:me/repo.git", "ssh_key"),
            AuthHint("ssh", "https://github.com/me/repo/settings/keys/new", github=True),
        )

    def test_without_url_or_auth(self) -> None:
        """No usable URL: the sentence without link. Public, or no choice: no link either."""
        self.assertEqual(auth_hint("", "https_token"), AuthHint("token"))
        self.assertEqual(auth_hint("", "ssh_key"), AuthHint("ssh"))
        self.assertEqual(auth_hint(GITLAB, "none"), AuthHint("none"))
        self.assertEqual(auth_hint(GITLAB, ""), AuthHint("read"))


class AuthHintViewTests(TestCase):
    """The partial the form swaps in, and the form's first render."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def test_partial(self) -> None:
        """The link to the settings page of the repository typed, opened in a new tab."""
        page = self.client.get(URL, {"url": GITLAB, "auth": "https_token"}, HTTP_HX_REQUEST="true")
        self.assertContains(
            page,
            f'<a href="{GITLAB}/-/settings/repository#js-deploy-tokens" target="_blank"'
            ' rel="noopener noreferrer">Create the deploy token</a>',
        )
        self.assertContains(page, 'id="source-auth-hint"')
        github = self.client.get(URL, {"url": "git@github.com:me/r.git", "auth": "ssh_key"})
        self.assertContains(github, 'Leave "Allow write access" unticked.')
        public = self.client.get(URL, {"url": GITLAB, "auth": "none"})
        self.assertContains(public, "Public repository: nothing to create.")

    def test_link_is_escaped(self) -> None:
        """A URL with markup is escaped in the link."""
        page = self.client.get(URL, {"url": 'https://h/"><b>x', "auth": "https_token"})
        self.assertNotContains(page, "<b>x")

    def test_form_renders_the_hint_and_asks_again(self) -> None:
        """The form shows the hint of its initial values (no JavaScript needed) and asks the
        server again on a change of the URL or the authentication; the token is never sent."""
        page = self.client.get(reverse("packs:source-new"))
        self.assertContains(page, "Create a read-only token on the Git server")
        self.assertContains(page, f'hx-get="{URL}"', count=2)
        self.assertContains(page, 'hx-include="#id_url, [name=auth]:checked"', count=2)
        self.assertNotContains(page, "pack-source-hint.js")

    def test_lab_user_refused(self) -> None:
        """Administrators only, like the pack pages."""
        self.client.force_login(make_user("user", Role.LAB_USER))
        self.assertEqual(self.client.get(URL).status_code, 403)
