"""Tests of the sign-in page, sign-out and the SSO entry point."""

from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.accounts.tests.test_oidc import OIDC_SETTINGS


class LoginViewTests(TestCase):
    """Username and password sign-in through ``ModelBackend``."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One active and one inactive local user."""
        cls.user = User.objects.create_user("alice", password="s3cret-pass")
        cls.inactive = User.objects.create_user("bob", password="s3cret-pass", is_active=False)

    def test_urls(self) -> None:
        """Sign-in and sign-out paths."""
        self.assertEqual(reverse("accounts:login"), "/login/")
        self.assertEqual(reverse("accounts:logout"), "/logout/")
        self.assertEqual(reverse("oidc_authentication_callback"), "/oidc/callback/")

    def test_page(self) -> None:
        """The page shows the local form and, with OIDC off, no SSO button."""
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "base_auth.html")
        self.assertContains(response, 'name="username"')
        self.assertContains(response, "novalidate")
        self.assertNotContains(response, "Sign in with")

    @override_settings(**OIDC_SETTINGS)
    def test_sso_button(self) -> None:
        """With OIDC on, the SSO button points at the OIDC flow and keeps ``next``."""
        response = self.client.get("/login/", {"next": "/labs/1/"})
        self.assertContains(response, "Sign in with SSO")
        self.assertContains(response, "Accounts come from the SSO")
        self.assertNotContains(response, "Arolo SSO")
        self.assertContains(response, 'href="/oidc/authenticate/?next=%2Flabs%2F1%2F"')
        # One story with the Users tab: accounts are created at the first SSO sign-in.
        self.assertContains(response, "yours is created at your first sign-in")
        self.assertNotContains(response, "created by an administrator")

    @override_settings(**OIDC_SETTINGS, OIDC_PROVIDER_NAME="Example SSO")
    def test_sso_provider_name(self) -> None:
        """``OIDC_PROVIDER_NAME`` names the provider on the button and in the footnote."""
        response = self.client.get("/login/")
        self.assertContains(response, "Sign in with Example SSO")
        self.assertContains(response, "Accounts come from Example SSO: yours")

    def test_fields_rendered_by_the_form(self) -> None:
        """The inputs come from ``LoginForm`` widgets, marked invalid with their error."""
        response = self.client.get("/login/")
        self.assertContains(
            response,
            '<input type="text" name="username" class="form-control" autocomplete="off" '
            'autofocus maxlength="150" required id="id_username">',
            html=True,
        )
        response = self.client.post("/login/", {"username": "", "password": ""})
        self.assertContains(response, 'class="form-control is-invalid"', count=2, status_code=422)
        self.assertContains(
            response,
            '<div class="invalid-feedback" id="id_username_error">This field is required.</div>',
            status_code=422,
            html=True,
        )

    def test_sign_in(self) -> None:
        """Good credentials sign in and go to ``next``."""
        response = self.client.post(
            "/login/", {"username": "alice", "password": "s3cret-pass", "next": "/?tag=core"}
        )
        self.assertRedirects(response, "/?tag=core", fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_next_the_user_cannot_open(self) -> None:
        """A ``next`` left by another user's session (an admin page, a lab not shared with
        the new user) lands on Labs instead of a 403 or a 404; an allowed one is followed."""
        from apps.accounts.roles import Role
        from apps.accounts.services.roles import set_role
        from apps.labs.tests.helpers import make_host, make_lab, make_user

        set_role(self.user, Role.LAB_USER)
        host = make_host()
        own = make_lab(self.user, host, "mine")
        other = make_lab(make_user("carol"), host, "theirs")
        cases = {
            f"/hosts/{host.pk}/?tab=settings": "/",
            "/activity/": "/",
            f"/labs/{other.pk}/?tab=settings": "/",
            f"/labs/{own.pk}/?tab=nodes": f"/labs/{own.pk}/?tab=nodes",
        }
        for next_url, landing in cases.items():
            with self.subTest(next=next_url):
                self.client.logout()
                response = self.client.post(
                    "/login/", {"username": "alice", "password": "s3cret-pass", "next": next_url}
                )
                self.assertRedirects(response, landing, fetch_redirect_response=False)

    def test_default_redirect(self) -> None:
        """Without ``next``, the user lands on ``/``."""
        response = self.client.post("/login/", {"username": "alice", "password": "s3cret-pass"})
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_unsafe_next_ignored(self) -> None:
        """An external ``next`` is not followed."""
        response = self.client.post(
            "/login/",
            {"username": "alice", "password": "s3cret-pass", "next": "https://evil.test/"},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_bad_password(self) -> None:
        """Wrong credentials: 422, error at the top, no session."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post("/login/", {"username": "alice", "password": "nope"})
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "callout--danger", status_code=422)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_missing_fields(self) -> None:
        """Empty fields show their error on the field."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post("/login/", {})
        self.assertContains(response, "is-invalid", status_code=422)
        self.assertContains(response, "invalid-feedback", status_code=422)

    def test_inactive_refused(self) -> None:
        """A deactivated account cannot sign in."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post("/login/", {"username": "bob", "password": "s3cret-pass"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_already_signed_in(self) -> None:
        """A signed-in user opening the page goes on."""
        self.client.force_login(self.user)
        response = self.client.get("/login/")
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_sso_failure_message(self) -> None:
        """The callback failure URL shows a message."""
        response = self.client.get("/login/", {"sso": "failed"})
        self.assertContains(response, "SSO sign-in failed")


class LogoutViewTests(TestCase):
    """Sign-out."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One user."""
        cls.user = User.objects.create_user("alice", password="s3cret-pass")

    def test_post(self) -> None:
        """POST ends the session and goes to the sign-in page."""
        self.client.force_login(self.user)
        response = self.client.post("/logout/")
        self.assertRedirects(response, "/login/")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_get_refused(self) -> None:
        """GET does not sign out."""
        self.client.force_login(self.user)
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.get("/logout/")
        self.assertEqual(response.status_code, 405)
        self.assertIn("_auth_user_id", self.client.session)


class SSOStartTests(TestCase):
    """``/oidc/authenticate/`` starts the code flow."""

    def test_disabled(self) -> None:
        """Without OIDC configured the entry point is a 404."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.get("/oidc/authenticate/")
        self.assertEqual(response.status_code, 404)

    @override_settings(**OIDC_SETTINGS)
    def test_redirect_to_provider(self) -> None:
        """With OIDC on, the user is sent to the provider with PKCE and the callback URL."""
        response = self.client.get("/oidc/authenticate/", {"next": "/labs/1/"})
        self.assertEqual(response.status_code, 302)
        location = urlparse(response["Location"])
        self.assertEqual(location.netloc, "sso.example.test")
        query = parse_qs(location.query)
        self.assertEqual(query["client_id"], ["netstudio"])
        self.assertEqual(query["redirect_uri"], ["http://testserver/oidc/callback/"])
        self.assertIn("code_challenge", query)
        self.assertEqual(self.client.session["oidc_login_next"], "/labs/1/")
