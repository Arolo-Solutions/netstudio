"""Tests of the local accounts: New user, the user dialog (password, deactivate, reactivate)
and Change password of the user menu.

Both paths of each HTMX view: fragment and ``HX-Trigger`` through htmx, full page or redirect
otherwise.
"""

import json

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.backends import OIDCBackend
from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services import get_role
from apps.accounts.services import teams as team_service
from apps.accounts.services import users as service
from apps.accounts.tests.test_oidc import OIDC_SETTINGS
from apps.api.services.tokens import authenticate
from apps.api.tests.helpers import make_token
from apps.labs.models import Lab
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_user

TEAMS_URL = reverse("accounts:teams")
USERS_URL = TEAMS_URL + "?tab=users"
NEW_URL = reverse("accounts:user_new")
GOOD = "plover-quartz-41"


def triggers(response, header: str = "HX-Trigger") -> dict:
    """Return the events of an ``HX-Trigger`` header."""
    return json.loads(response.get(header, "{}"))


def new_user_data(**changes) -> dict:
    """POST data of a valid New user form."""
    data = {
        "username": "nina",
        "email": "nina@example.com",
        "first_name": "Nina",
        "last_name": "Berg",
        "role": Role.VIEWER,
        "password1": GOOD,
        "password2": GOOD,
    }
    data.update(changes)
    return data


class UsersTestCase(TestCase):
    """An administrator, a lab user owning a lab, a viewer and an SSO account."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Build the accounts."""
        cls.admin = make_user("alice", Role.ADMINISTRATOR)
        cls.lab_user = make_user("amine", Role.LAB_USER)
        cls.viewer = make_user("bea", Role.VIEWER)
        cls.sso = make_user("sso-user", Role.LAB_USER)
        cls.sso.oidc_sub = "sub-1"
        cls.sso.set_unusable_password()
        cls.sso.save()
        cls.lab = make_lab(cls.lab_user, make_host(), name="bgp-peering")

    def setUp(self) -> None:
        """Sign the administrator in."""
        self.client.force_login(self.admin)


class PermissionTests(UsersTestCase):
    """The user views are for administrators; Change password is for any signed-in user."""

    def test_lab_user_and_viewer_get_403(self) -> None:
        """Every administrator view refuses a lab user and a viewer, on GET and POST."""
        urls = [
            NEW_URL,
            reverse("accounts:user_edit", args=[self.lab_user.pk]),
            reverse("accounts:user_password", args=[self.lab_user.pk]),
            reverse("accounts:user_active", args=[self.lab_user.pk]),
        ]
        for user in (self.lab_user, self.viewer):
            self.client.force_login(user)
            for url in urls:
                for method in ("get", "post"):
                    with self.subTest(user=user.username, url=url, method=method):
                        response = getattr(self.client, method)(url)
                        self.assertEqual(response.status_code, 403)
        self.lab_user.refresh_from_db()
        self.assertTrue(self.lab_user.is_active)

    def test_own_password_open_to_every_role(self) -> None:
        """A viewer opens Change password."""
        self.client.force_login(self.viewer)
        response = self.client.get(reverse("accounts:own_password"), **HTMX)
        self.assertEqual(response.status_code, 200)


class UserCreateTests(UsersTestCase):
    """New user."""

    def test_dialog(self) -> None:
        """Through htmx the form is a dialog; the role defaults to Lab user."""
        response = self.client.get(NEW_URL, **HTMX)
        self.assertContains(response, 'id="user-modal"')
        self.assertContains(response, '<option value="lab_user" selected>')
        self.assertContains(response, 'type="password" name="password1"')
        self.assertContains(response, "At least 8 characters")
        self.assertNotIn("<html", response.content.decode())

    def test_full_page(self) -> None:
        """Without htmx the form is a page."""
        response = self.client.get(NEW_URL)
        self.assertContains(response, "<h1>New user</h1>", html=True)

    def test_page_offers_new_user(self) -> None:
        """The Teams and users page has the New user button."""
        response = self.client.get(USERS_URL)
        self.assertContains(response, f'hx-get="{NEW_URL}"')

    def test_create_htmx(self) -> None:
        """The account is made with its role and password; the Users tab comes back out of
        band with the count, a toast and the dialog closed."""
        response = self.client.post(NEW_URL, new_user_data(), **HTMX)
        self.assertEqual(response.status_code, 200)
        user = User.objects.get(username="nina")
        self.assertEqual(get_role(user), Role.VIEWER)
        self.assertEqual((user.email, user.get_full_name()), ("nina@example.com", "Nina Berg"))
        self.assertTrue(user.check_password(GOOD))
        self.assertFalse(user.is_superuser)
        self.assertIsNone(user.oidc_sub)
        self.assertEqual(triggers(response)["notify"]["message"], "User nina created")
        settle = triggers(response, "HX-Trigger-After-Settle")
        self.assertEqual(settle["close-modal"], {"modal_id": "*"})
        self.assertContains(response, 'id="users-pane" hx-swap-oob="true"')
        self.assertContains(response, f'id="user-{user.pk}"')
        self.assertContains(response, 'id="user-count" hx-swap-oob="true">5<')

    def test_create_full_page(self) -> None:
        """Without htmx the POST redirects to the Users tab."""
        response = self.client.post(NEW_URL, new_user_data())
        self.assertRedirects(response, USERS_URL)
        self.assertTrue(User.objects.filter(username="nina").exists())

    def test_new_user_signs_in(self) -> None:
        """The new account signs in with its password and has its role."""
        self.client.post(NEW_URL, new_user_data(role=Role.LAB_USER), **HTMX)
        self.client.logout()
        response = self.client.post("/login/", {"username": "nina", "password": GOOD})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_role(User.objects.get(username="nina")), Role.LAB_USER)

    def test_email_and_names_optional(self) -> None:
        """Username, role and password are enough."""
        data = new_user_data(email="", first_name="", last_name="")
        self.client.post(NEW_URL, data, **HTMX)
        self.assertTrue(User.objects.filter(username="nina", email="").exists())

    def test_invalid(self) -> None:
        """Each refusal comes back on its field, with status 422, and creates nothing."""
        cases = {
            "password2": new_user_data(password2="plover-quartz-42"),
            "password2 ": new_user_data(password1="12345678", password2="12345678"),
            "username": new_user_data(username="AMINE"),
            "email": new_user_data(email="NINA@example.com", username="nina2"),
            "role": new_user_data(role="root"),
        }
        User.objects.filter(pk=self.viewer.pk).update(email="nina@example.com")
        for field, data in cases.items():
            with self.subTest(field=field):
                response = self.client.post(NEW_URL, data, **HTMX)
                self.assertEqual(response.status_code, 422)
                self.assertContains(response, "is-invalid", status_code=422)
                self.assertFalse(User.objects.filter(username__in=["nina", "nina2"]).exists())
        response = self.client.post(NEW_URL, cases["password2"], **HTMX)
        self.assertContains(response, "The two passwords differ.", status_code=422)
        response = self.client.post(NEW_URL, cases["password2 "], **HTMX)
        self.assertContains(response, "This password is too common.", status_code=422)


class UserEditTests(UsersTestCase):
    """The user dialog."""

    def url(self, user) -> str:
        """URL of the dialog of ``user``."""
        return reverse("accounts:user_edit", args=[user.pk])

    def test_local_account(self) -> None:
        """A local account: the password form and Deactivate."""
        response = self.client.get(self.url(self.lab_user), **HTMX)
        self.assertContains(response, 'id="user-edit-modal"')
        self.assertContains(response, 'name="new_password1"')
        self.assertContains(response, "Deactivate amine")
        self.assertContains(response, "amine · Lab user · Local account")

    def test_sso_account(self) -> None:
        """An SSO account: no password form, the reason instead."""
        response = self.client.get(self.url(self.sso), **HTMX)
        self.assertNotContains(response, 'name="new_password1"')
        self.assertContains(response, "its password is managed there")
        self.assertContains(response, "SSO account")
        self.assertContains(response, "Signs in through the SSO")
        with override_settings(OIDC_PROVIDER_NAME="Example SSO"):
            response = self.client.get(self.url(self.sso), **HTMX)
        self.assertContains(response, "Signs in through Example SSO")

    def test_own_account_cannot_be_deactivated(self) -> None:
        """The administrator's own dialog shows Deactivate disabled, with the reason."""
        response = self.client.get(self.url(self.admin), **HTMX)
        self.assertContains(response, 'disabled title="You cannot deactivate your own account."')

    def test_full_page(self) -> None:
        """Without htmx the dialog is a page."""
        response = self.client.get(self.url(self.lab_user))
        self.assertContains(response, "<h1>amine</h1>", html=True)

    def test_row_opens_the_dialog(self) -> None:
        """The name and the edit button of a row open the dialog; a deactivated user shows."""
        User.objects.filter(pk=self.viewer.pk).update(is_active=False)
        response = self.client.get(USERS_URL, **HTMX)
        self.assertContains(response, f'hx-get="{self.url(self.lab_user)}"', count=2)
        self.assertContains(response, '<span class="badge badge--gray">Deactivated</span>')


class UserPasswordTests(UsersTestCase):
    """A new password set by an administrator."""

    def url(self, user) -> str:
        """URL of the password form of ``user``."""
        return reverse("accounts:user_password", args=[user.pk])

    def test_set_htmx(self) -> None:
        """The password changes; toast and dialog closed."""
        data = {"new_password1": GOOD, "new_password2": GOOD}
        response = self.client.post(self.url(self.lab_user), data, **HTMX)
        self.lab_user.refresh_from_db()
        self.assertTrue(self.lab_user.check_password(GOOD))
        self.assertEqual(triggers(response)["notify"]["message"], "New password set for amine")
        self.assertIn("close-modal", triggers(response, "HX-Trigger-After-Settle"))

    def test_set_full_page(self) -> None:
        """Without htmx the POST redirects to the Users tab."""
        data = {"new_password1": GOOD, "new_password2": GOOD}
        response = self.client.post(self.url(self.lab_user), data)
        self.assertRedirects(response, USERS_URL)

    def test_invalid(self) -> None:
        """A weak or mismatched password comes back in the dialog with status 422."""
        data = {"new_password1": "amine", "new_password2": "amine"}
        response = self.client.post(self.url(self.lab_user), data, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, 'id="user-edit-modal"', status_code=422)
        self.assertContains(response, "This password is too short.", status_code=422)
        self.lab_user.refresh_from_db()
        self.assertTrue(self.lab_user.check_password("pw"))

    def test_sso_account_refused(self) -> None:
        """The password of an SSO account stays unusable."""
        data = {"new_password1": GOOD, "new_password2": GOOD}
        response = self.client.post(self.url(self.sso), data, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.sso.refresh_from_db()
        self.assertFalse(self.sso.has_usable_password())

    def test_own_password_keeps_the_session(self) -> None:
        """An administrator who sets their own password stays signed in."""
        data = {"new_password1": GOOD, "new_password2": GOOD}
        self.client.post(self.url(self.admin), data, **HTMX)
        self.assertEqual(self.client.get(TEAMS_URL).status_code, 200)

    def test_get_goes_to_the_dialog(self) -> None:
        """A GET goes to the user dialog."""
        response = self.client.get(self.url(self.lab_user))
        self.assertRedirects(response, reverse("accounts:user_edit", args=[self.lab_user.pk]))


class UserActiveTests(UsersTestCase):
    """Deactivate and reactivate."""

    def url(self, user) -> str:
        """URL of the activation of ``user``."""
        return reverse("accounts:user_active", args=[user.pk])

    def test_deactivate(self) -> None:
        """The user cannot sign in, their token stops, their labs stay."""
        token = make_token(self.lab_user)
        self.assertIsNotNone(authenticate(f"Bearer {token}"))
        response = self.client.post(self.url(self.lab_user), {"active": "0"}, **HTMX)
        self.assertEqual(triggers(response)["notify"]["message"], "amine deactivated")
        self.assertContains(response, 'id="users-pane" hx-swap-oob="true"')
        self.lab_user.refresh_from_db()
        self.assertFalse(self.lab_user.is_active)
        self.assertIsNone(authenticate(f"Bearer {token}"))
        self.assertTrue(Lab.objects.filter(pk=self.lab.pk, owner=self.lab_user).exists())
        self.client.logout()
        response = self.client.post("/login/", {"username": "amine", "password": "pw"})
        self.assertEqual(response.status_code, 422)

    def test_session_ends(self) -> None:
        """A signed-in user who is deactivated loses the session at the next request."""
        other = self.client_class()
        other.force_login(self.lab_user)
        self.assertEqual(other.get("/").status_code, 200)
        self.client.post(self.url(self.lab_user), {"active": "0"}, **HTMX)
        self.assertEqual(other.get("/").status_code, 302)

    def test_reactivate(self) -> None:
        """Reactivated, the user signs in again and the token works again."""
        token = make_token(self.lab_user)
        self.client.post(self.url(self.lab_user), {"active": "0"})
        response = self.client.post(self.url(self.lab_user), {"active": "1"})
        self.assertRedirects(response, USERS_URL)
        self.lab_user.refresh_from_db()
        self.assertTrue(self.lab_user.is_active)
        self.assertIsNotNone(authenticate(f"Bearer {token}"))

    def test_own_account_refused(self) -> None:
        """An administrator cannot deactivate themselves."""
        response = self.client.post(self.url(self.admin), {"active": "0"}, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.assertIn("your own account", triggers(response)["notify"]["message"])
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_last_active_administrator_refused(self) -> None:
        """The service never deactivates the last active administrator."""
        superuser = User.objects.create_superuser("root", password="pw")
        superuser.is_active = False
        superuser.save()
        self.assertTrue(service.is_last_active_administrator(self.admin))
        with self.assertRaises(team_service.TeamChangeRefused):
            service.set_active(superuser, self.admin, False)
        other = make_user("zoe", Role.ADMINISTRATOR)
        self.assertFalse(service.is_last_active_administrator(self.admin))
        service.set_active(other, self.admin, False)
        self.admin.refresh_from_db()
        self.assertFalse(self.admin.is_active)

    def test_inactive_sso_session_ends(self) -> None:
        """The OIDC backend drops the session of a deactivated account, as ``ModelBackend``."""
        backend = OIDCBackend.__new__(OIDCBackend)
        backend.UserModel = User
        self.assertEqual(backend.get_user(self.sso.pk), self.sso)
        User.objects.filter(pk=self.sso.pk).update(is_active=False)
        self.assertIsNone(backend.get_user(self.sso.pk))


class RoleRuleTests(UsersTestCase):
    """The rules added to the role change."""

    def test_last_active_administrator_not_demoted(self) -> None:
        """The service refuses to demote the last active administrator."""
        actor = User.objects.create_superuser("root", password="pw", is_active=False)
        with self.assertRaises(team_service.TeamChangeRefused):
            team_service.change_role(actor, self.admin, Role.LAB_USER)
        self.assertEqual(get_role(self.admin), Role.ADMINISTRATOR)

    def test_demoted_superuser_stops_being_one(self) -> None:
        """A superuser given another role is no longer an administrator."""
        superuser = User.objects.create_superuser("root", password="pw")
        response = self.client.post(
            reverse("accounts:user_role", args=[superuser.pk]), {"role": Role.VIEWER}, **HTMX
        )
        self.assertEqual(triggers(response)["notify"]["status"], "success")
        superuser.refresh_from_db()
        self.assertFalse(superuser.is_superuser)
        self.assertEqual(get_role(superuser), Role.VIEWER)


class OwnPasswordTests(UsersTestCase):
    """Change password, from the user menu."""

    URL = reverse("accounts:own_password")

    def setUp(self) -> None:
        """Sign the lab user in."""
        self.client.force_login(self.lab_user)

    def test_menu_entry(self) -> None:
        """A local account has the entry in the user menu; an SSO account has not."""
        self.assertContains(self.client.get("/"), f'hx-get="{self.URL}"')
        self.client.force_login(self.sso)
        self.assertNotContains(self.client.get("/"), f'hx-get="{self.URL}"')

    def test_dialog_and_page(self) -> None:
        """A dialog through htmx, a page otherwise."""
        self.assertContains(self.client.get(self.URL, **HTMX), 'id="password-modal"')
        self.assertContains(self.client.get(self.URL), "<h1>Change password</h1>", html=True)

    def test_change_htmx(self) -> None:
        """The password changes, the session stays, toast and dialog closed."""
        data = {"old_password": "pw", "new_password1": GOOD, "new_password2": GOOD}
        response = self.client.post(self.URL, data, **HTMX)
        self.assertEqual(triggers(response)["notify"]["message"], "Password changed")
        settle = triggers(response, "HX-Trigger-After-Settle")
        self.assertEqual(settle["close-modal"], {"modal_id": "password-modal"})
        self.lab_user.refresh_from_db()
        self.assertTrue(self.lab_user.check_password(GOOD))
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_change_full_page(self) -> None:
        """Without htmx the POST redirects to the home page."""
        data = {"old_password": "pw", "new_password1": GOOD, "new_password2": GOOD}
        self.assertRedirects(self.client.post(self.URL, data), "/")

    def test_wrong_current_password(self) -> None:
        """The current password is checked first."""
        data = {"old_password": "nope", "new_password1": GOOD, "new_password2": GOOD}
        response = self.client.post(self.URL, data, **HTMX)
        self.assertContains(response, "This is not your current password.", status_code=422)

    def test_sso_account(self) -> None:
        """An SSO account reads why and cannot post."""
        self.client.force_login(self.sso)
        response = self.client.get(self.URL, **HTMX)
        self.assertContains(response, "Your account signs in through the SSO")
        self.assertNotContains(response, 'name="old_password"')
        data = {"old_password": "", "new_password1": GOOD, "new_password2": GOOD}
        self.assertEqual(self.client.post(self.URL, data, **HTMX).status_code, 403)


class WordingTests(UsersTestCase):
    """No page sends a user to the Django admin or to ``createsuperuser``."""

    def test_login_footnote(self) -> None:
        """Without SSO the sign-in page says to ask an administrator."""
        self.client.logout()
        response = self.client.get("/login/")
        self.assertContains(response, "Ask an administrator for an account.")
        self.assertNotContains(response, "Django admin")
        self.assertNotContains(response, "createsuperuser")
        with override_settings(**OIDC_SETTINGS):
            response = self.client.get("/login/")
        self.assertContains(response, "For a local account, ask an administrator.")
        self.assertNotContains(response, "Django admin")

    def test_users_callout(self) -> None:
        """The Users tab says New user makes local accounts."""
        response = self.client.get(USERS_URL, **HTMX)
        self.assertContains(response, "New user makes an account with its role and password.")
        self.assertNotContains(response, "Django admin")
        self.assertNotContains(response, "createsuperuser")
