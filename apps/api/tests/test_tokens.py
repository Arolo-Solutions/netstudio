"""Personal API tokens: creation, hashing, authentication, expiry, revocation, pages."""

import re
from datetime import timedelta

import time_machine
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.api.models import ApiToken
from apps.api.services.tokens import (
    MAX_ACTIVE_TOKENS,
    TokenRefused,
    authenticate,
    create_token,
    revoke_token,
)
from apps.hosts.services import hash_secret
from apps.labs.tests.helpers import HTMX, make_user


class TokenServiceTests(TestCase):
    """``create_token``, ``authenticate``, ``revoke_token``."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab user and an administrator."""
        cls.user = make_user("alice")
        cls.admin = make_user("root", Role.ADMINISTRATOR)

    def test_token_shown_once_hash_stored(self) -> None:
        """The token starts with nst_; only its SHA-256 is stored, with a short prefix."""
        token, secret = create_token(self.user, "claude", ApiToken.Scope.READ, 30)
        self.assertTrue(secret.startswith("nst_"))
        self.assertGreaterEqual(len(secret), 40)
        self.assertEqual(token.token_hash, hash_secret(secret))
        self.assertEqual(token.prefix, secret[:10])
        self.assertNotIn(secret, str(ApiToken.objects.filter(pk=token.pk).values().first()))
        self.assertAlmostEqual(
            token.expires_at, timezone.now() + timedelta(days=30), delta=timedelta(minutes=1)
        )

    def test_authenticate(self) -> None:
        """A valid header gives the token; it records when and from where it was used."""
        token, secret = create_token(self.user, "claude", ApiToken.Scope.WRITE, 90)
        found = authenticate(f"Bearer {secret}", "10.0.0.7")
        self.assertEqual(found.pk, token.pk)
        token.refresh_from_db()
        self.assertEqual(token.last_used_ip, "10.0.0.7")
        self.assertIsNotNone(token.last_used_at)

    def test_refused_headers(self) -> None:
        """Another scheme, another prefix, a wrong or overlong token: None."""
        _, secret = create_token(self.user, "claude", ApiToken.Scope.READ, 30)
        for header in (
            "",
            secret,
            f"Basic {secret}",
            f"Bearer {secret}x",
            "Bearer nse_abc",
            "Bearer nst_" + "a" * 500,
        ):
            with self.subTest(header=header[:20]):
                self.assertIsNone(authenticate(header))

    def test_expired_revoked_inactive_no_role(self) -> None:
        """An expired or revoked token, an inactive user or one without a role: None."""
        token, secret = create_token(self.user, "claude", ApiToken.Scope.READ, 30)
        with time_machine.travel(timezone.now() + timedelta(days=31)):
            self.assertIsNone(authenticate(f"Bearer {secret}"))
        self.assertIsNotNone(authenticate(f"Bearer {secret}"))
        self.user.is_active = False
        self.user.save()
        self.assertIsNone(authenticate(f"Bearer {secret}"))
        self.user.is_active = True
        self.user.save()
        self.user.groups.clear()
        self.assertIsNone(authenticate(f"Bearer {secret}"))
        self.user.groups.clear()
        other = make_user("bob")
        token, secret = create_token(other, "x", ApiToken.Scope.READ, 30)
        self.assertTrue(revoke_token(token, other))
        self.assertFalse(revoke_token(token, other))
        self.assertIsNone(authenticate(f"Bearer {secret}"))

    def test_never_expires_admins_only(self) -> None:
        """Only an administrator creates a token without expiry; other choices are refused."""
        with self.assertRaisesMessage(TokenRefused, "administrators"):
            create_token(self.user, "x", ApiToken.Scope.READ, None)
        token, _ = create_token(self.admin, "ci", ApiToken.Scope.WRITE, None)
        self.assertIsNone(token.expires_at)
        for name, scope, days in (("", "read", 30), ("x", "admin", 30), ("x", "read", 7)):
            with self.subTest(name=name, scope=scope, days=days), self.assertRaises(TokenRefused):
                create_token(self.user, name, scope, days)

    def test_never_expiring_needs_an_administrator(self) -> None:
        """A never-expiring token stops when its user is no longer an administrator."""
        from apps.accounts.services import set_role

        token, secret = create_token(self.admin, "ci", ApiToken.Scope.WRITE, None)
        self.assertIsNotNone(authenticate(f"Bearer {secret}"))
        set_role(self.admin, Role.LAB_USER)
        self.assertIsNone(authenticate(f"Bearer {secret}"))
        self.assertEqual(ApiToken.objects.get(pk=token.pk).status, "suspended")
        set_role(self.admin, Role.ADMINISTRATOR)
        self.assertIsNotNone(authenticate(f"Bearer {secret}"))

    def test_no_role_no_token_and_cap(self) -> None:
        """A user without a role gets none; a user holds at most MAX_ACTIVE_TOKENS."""
        with self.assertRaisesMessage(TokenRefused, "no role"):
            create_token(make_user("waiting", None), "x", ApiToken.Scope.READ, 30)
        for index in range(MAX_ACTIVE_TOKENS):
            create_token(self.user, f"t{index}", ApiToken.Scope.READ, 30)
        with self.assertRaisesMessage(TokenRefused, "revoke one"):
            create_token(self.user, "one more", ApiToken.Scope.READ, 30)


class TokenPageTests(TestCase):
    """``/tokens/`` pages and the admin tab of the Teams page."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two lab users and an administrator."""
        cls.user = make_user("alice")
        cls.other = make_user("bob")
        cls.admin = make_user("root", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        """Sign alice in."""
        self.client.force_login(self.user)

    def test_list_shows_own_tokens(self) -> None:
        """The page lists the user's tokens, never another user's, never a token value."""
        create_token(self.user, "mine", ApiToken.Scope.READ, 30)
        create_token(self.other, "theirs", ApiToken.Scope.READ, 30)
        response = self.client.get(reverse("tokens:list"))
        self.assertContains(response, "mine")
        self.assertNotContains(response, "theirs")
        self.assertContains(response, "claude mcp add --transport http netstudio")
        self.assertContains(self.client.get("/"), reverse("tokens:list"))

    def test_create_shows_token_once(self) -> None:
        """The dialog creates the token and shows it with the Claude Code command."""
        dialog = self.client.get(reverse("tokens:new"), **HTMX)
        self.assertContains(dialog, "New API token")
        self.assertNotContains(dialog, "Never (administrators)")
        response = self.client.post(
            reverse("tokens:new"), {"name": "claude", "scope": "write", "expiry": "90"}, **HTMX
        )
        token = ApiToken.objects.get(user=self.user)
        self.assertEqual(token.scope, ApiToken.Scope.WRITE)
        self.assertContains(response, token.prefix)
        self.assertContains(response, "Authorization: Bearer nst_")
        self.assertEqual(response["HX-Trigger"], "tokens-changed")
        secret = re.search(r"nst_[A-Za-z0-9_-]{40,}", response.content.decode()).group(0)
        self.assertEqual(token.token_hash, hash_secret(secret))
        listing = self.client.get(reverse("tokens:list"))
        self.assertNotContains(listing, secret)

    def test_create_invalid(self) -> None:
        """A missing name or a never expiry of a lab user come back with 422."""
        for data in (
            {"name": "", "scope": "read", "expiry": "30"},
            {"name": "x", "scope": "read", "expiry": "never"},
        ):
            with self.subTest(data=data):
                response = self.client.post(reverse("tokens:new"), data, **HTMX)
                self.assertEqual(response.status_code, 422)
        self.assertFalse(ApiToken.objects.exists())

    def test_revoke_own_not_others(self) -> None:
        """A user revokes their token; another user's token is a 404."""
        mine, _ = create_token(self.user, "mine", ApiToken.Scope.READ, 30)
        theirs, _ = create_token(self.other, "theirs", ApiToken.Scope.READ, 30)
        url = reverse("tokens:revoke", args=[theirs.pk])
        self.assertEqual(self.client.get(url, **HTMX).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertContains(
            self.client.get(reverse("tokens:revoke", args=[mine.pk]), **HTMX), "Revoke mine?"
        )
        response = self.client.post(reverse("tokens:revoke", args=[mine.pk]), **HTMX)
        self.assertEqual(response["HX-Redirect"], reverse("tokens:list"))
        mine.refresh_from_db()
        theirs.refresh_from_db()
        self.assertIsNotNone(mine.revoked_at)
        self.assertIsNone(theirs.revoked_at)

    def test_admin_tab_and_revoke(self) -> None:
        """The Teams page of an administrator lists every token; they revoke any of them."""
        theirs, _ = create_token(self.other, "theirs", ApiToken.Scope.READ, 30)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("accounts:teams") + "?tab=tokens")
        self.assertContains(response, "theirs")
        self.assertContains(response, "API tokens")
        response = self.client.post(
            reverse("tokens:revoke", args=[theirs.pk]), {"next": "admin"}, **HTMX
        )
        self.assertEqual(response["HX-Redirect"], reverse("accounts:teams") + "?tab=tokens")
        theirs.refresh_from_db()
        self.assertEqual(theirs.revoked_by, self.admin)
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("accounts:teams") + "?tab=tokens").status_code, 403
        )

    def test_no_role_refused(self) -> None:
        """A user waiting for a role has no token page."""
        self.client.force_login(make_user("waiting", None))
        self.assertEqual(self.client.get(reverse("tokens:list")).status_code, 403)
