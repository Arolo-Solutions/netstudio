"""Tests of the OIDC backend with a mocked provider: user matching on ``oidc_sub``
then email, account creation with the default role."""

from unittest import mock

from django.test import RequestFactory, TestCase, override_settings

from apps.accounts.backends import OIDCBackend
from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services import get_role, set_role
from apps.accounts.signals import SignInRefused, provider_sign_in

OIDC_SETTINGS = {
    "OIDC_ENABLED": True,
    "OIDC_RP_CLIENT_ID": "netstudio",
    "OIDC_RP_CLIENT_SECRET": "test-secret",
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://sso.example.test/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://sso.example.test/token",
    "OIDC_OP_USER_ENDPOINT": "https://sso.example.test/userinfo",
    "OIDC_OP_JWKS_ENDPOINT": "https://sso.example.test/keys",
    "AUTHENTICATION_BACKENDS": [
        "apps.accounts.backends.OIDCBackend",
        "django.contrib.auth.backends.ModelBackend",
    ],
}


def claims(sub: str = "sub-alice", email: str = "alice@example.test", **extra) -> dict:
    """Return userinfo claims as the provider sends them."""
    return {"sub": sub, "email": email, **extra}


@override_settings(**OIDC_SETTINGS)
class OIDCBackendTests(TestCase):
    """``OIDCBackend.authenticate`` against a mocked provider."""

    def sign_in(self, userinfo: dict) -> User | None:
        """Run the code exchange of the callback with ``userinfo`` from the provider."""
        request = RequestFactory().get("/oidc/callback/", {"code": "c0de", "state": "st4te"})
        request.session = {}
        backend = OIDCBackend()
        with (
            mock.patch.object(
                backend, "get_token", return_value={"id_token": "id", "access_token": "acc"}
            ),
            mock.patch.object(backend, "verify_token", return_value={"sub": userinfo.get("sub")}),
            mock.patch.object(backend, "get_userinfo", return_value=userinfo),
        ):
            return backend.authenticate(request, nonce="n", code_verifier="v")

    def test_match_on_sub_first(self) -> None:
        """The subject wins over the email: the linked account is used."""
        linked = User.objects.create_user("alice", email="old@example.test", oidc_sub="sub-alice")
        User.objects.create_user("other", email="alice@example.test")
        user = self.sign_in(claims())
        self.assertEqual(user, linked)

    def test_receiver_refuses_the_sign_in(self) -> None:
        """A receiver of the signal can refuse: no session, and no account left behind."""

        def refuse(**kwargs) -> None:
            raise SignInRefused("no")

        provider_sign_in.connect(refuse)
        self.addCleanup(provider_sign_in.disconnect, refuse)
        self.assertIsNone(self.sign_in(claims()))
        self.assertFalse(User.objects.filter(oidc_sub="sub-alice").exists())

    def test_update_from_claims(self) -> None:
        """Email and names are refreshed from the SSO at each sign-in."""
        User.objects.create_user("alice", email="old@example.test", oidc_sub="sub-alice")
        user = self.sign_in(claims(given_name="Alice", family_name="Martin"))
        user.refresh_from_db()
        self.assertEqual(
            (user.email, user.first_name, user.last_name),
            ("alice@example.test", "Alice", "Martin"),
        )

    def test_match_on_email_links_sub(self) -> None:
        """An unlinked account with the same email (any case) is linked to the subject."""
        local = User.objects.create_user("alice", email="Alice@Example.test")
        set_role(local, Role.ADMINISTRATOR)
        user = self.sign_in(claims())
        self.assertEqual(user, local)
        local.refresh_from_db()
        self.assertEqual(local.oidc_sub, "sub-alice")
        self.assertEqual(get_role(local), Role.ADMINISTRATOR)
        self.assertEqual(User.objects.count(), 1)

    def test_email_of_linked_account_not_taken_over(self) -> None:
        """An account linked to another subject is not matched by email: a new one is made."""
        other = User.objects.create_user("alice", email="alice@example.test", oidc_sub="sub-x")
        user = self.sign_in(claims())
        self.assertNotEqual(user, other)
        self.assertEqual(user.oidc_sub, "sub-alice")

    def test_create_with_default_role(self) -> None:
        """No match: the account is created with the Lab user role and no usable password."""
        user = self.sign_in(claims(preferred_username="alice", given_name="Alice"))
        self.assertEqual(user.username, "alice")
        self.assertEqual(user.oidc_sub, "sub-alice")
        self.assertEqual(user.first_name, "Alice")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(get_role(user), Role.LAB_USER)

    def test_username_fallbacks(self) -> None:
        """A taken username falls back to the email, then to the subject."""
        User.objects.create_user("alice")
        user = self.sign_in(claims(preferred_username="alice"))
        self.assertEqual(user.username, "alice@example.test")
        User.objects.create_user("bob@example.test")
        user = self.sign_in(claims(sub="sub-bob", email="bob@example.test"))
        self.assertEqual(user.username, "sso-sub-bob")

    def test_several_email_matches_refused(self) -> None:
        """Two unlinked accounts with the email: refuse rather than pick one."""
        User.objects.create_user("a1", email="alice@example.test")
        User.objects.create_user("a2", email="ALICE@example.test")
        with self.assertLogs("mozilla_django_oidc.auth", level="WARNING"):
            self.assertIsNone(self.sign_in(claims()))

    def test_missing_email_refused(self) -> None:
        """With the email scope, claims without an email are refused."""
        with self.assertLogs("mozilla_django_oidc.auth", level="WARNING"):
            self.assertIsNone(self.sign_in({"sub": "sub-alice"}))
        self.assertFalse(User.objects.exists())

    def test_missing_sub_refused(self) -> None:
        """Claims without a subject are refused."""
        with self.assertLogs("mozilla_django_oidc.auth", level="WARNING"):
            self.assertIsNone(self.sign_in({"email": "alice@example.test"}))

    def test_inactive_refused(self) -> None:
        """A deactivated account cannot sign in through the SSO."""
        User.objects.create_user("alice", oidc_sub="sub-alice", is_active=False)
        with self.assertLogs("apps.accounts.backends", level="WARNING"):
            self.assertIsNone(self.sign_in(claims()))

    def test_no_code_no_user(self) -> None:
        """Without a code (a password sign-in), the backend does not authenticate."""
        request = RequestFactory().post("/login/")
        self.assertIsNone(OIDCBackend().authenticate(request, username="a", password="b"))
