"""Tests of the access mixins and the 403 handler.

Each role on an admin page, through both the HTMX and the full-page paths.
"""

import ast
import json
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.shortcuts import resolve_url
from django.test import SimpleTestCase, TestCase, override_settings

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services import set_role
from apps.core import mixins
from apps.core.mixins import user_has_role
from apps.labs.models import LabShare
from apps.labs.tests.helpers import make_host, make_lab

HTMX = {"HTTP_HX_REQUEST": "true"}
ADMIN_URL = "/test/admin/"


def make_user(username: str, role: Role | None = None, **extra) -> User:
    """Create a user with ``role`` (no role group when None)."""
    user = User.objects.create_user(username, password="pw", **extra)
    if role:
        set_role(user, role)
    return user


@override_settings(ROOT_URLCONF="apps.core.tests.urls")
class RoleRequiredMixinTests(TestCase):
    """``RoleRequiredMixin`` lets administrators in and refuses every other role."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One user per role, one without a role and a superuser without a role group."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.lab_user = make_user("lab", Role.LAB_USER)
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.no_role = make_user("nobody")
        cls.superuser = User.objects.create_superuser("root", password="pw")

    def get(self, user: User | None, htmx: bool, url: str = ADMIN_URL, refused: bool = False):
        """GET ``url`` as ``user`` (anonymous when None), through htmx or not.

        A refusal is logged by ``django.request`` as a warning, checked when ``refused``.
        """
        if user:
            self.client.force_login(user)
        headers = HTMX if htmx else {}
        if refused:
            with self.assertLogs("django.request", level="WARNING"):
                return self.client.get(url, **headers)
        return self.client.get(url, **headers)

    def test_administrator_full_page(self) -> None:
        """An administrator gets the full page."""
        response = self.get(self.admin, htmx=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<aside class="ar-rail">')

    def test_administrator_htmx(self) -> None:
        """An administrator gets the fragment through htmx."""
        response = self.get(self.admin, htmx=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), "<p>admin fragment</p>")

    def test_superuser_counts_as_administrator(self) -> None:
        """A superuser without a role group is let in."""
        self.assertEqual(self.get(self.superuser, htmx=False).status_code, 200)

    def test_refused_roles_full_page(self) -> None:
        """Lab users, viewers and users without a role get the 403 page."""
        for user in (self.lab_user, self.viewer, self.no_role):
            with self.subTest(user=user.username):
                response = self.get(user, htmx=False, refused=True)
                self.assertEqual(response.status_code, 403)
                html = response.content.decode()
                self.assertIn("<h2>No permission</h2>", html)
                self.assertIn("<h3>Access denied</h3>", html)
                self.assertIn("HX-Request", response["Vary"])

    def test_refused_roles_htmx(self) -> None:
        """Through htmx, the refusal is a bare 403 fragment, not a page."""
        for user in (self.lab_user, self.viewer, self.no_role):
            with self.subTest(user=user.username):
                response = self.get(user, htmx=True, refused=True)
                self.assertEqual(response.status_code, 403)
                html = response.content.decode()
                self.assertIn('<div class="callout callout--danger" role="alert">', html)
                self.assertIn("<b>Access denied</b>", html)
                self.assertNotIn("<html", html)
                self.assertNotIn("ns-error__code", html)
                self.assertIn("HX-Request", response["Vary"])
                # A refused GET shows the refusal in its target (a tab, a dialog).
                self.assertFalse(response.has_header("HX-Reswap"))
                self.assertFalse(response.has_header("HX-Trigger"))

    def test_refused_roles_post(self) -> None:
        """A POST is refused with the same 403 as a GET, through htmx or as a full page."""
        for user in (self.lab_user, self.viewer, self.no_role):
            self.client.force_login(user)
            for htmx in (False, True):
                with self.subTest(user=user.username, htmx=htmx):
                    with self.assertLogs("django.request", level="WARNING"):
                        response = self.client.post(ADMIN_URL, **(HTMX if htmx else {}))
                    self.assertEqual(response.status_code, 403)
                    html = response.content.decode()
                    self.assertNotIn("admin posted", html)
                    self.assertEqual("<html" in html, not htmx)
                    self.assertIn("Access denied", html)
                    self.assertIn("HX-Request", response["Vary"])
        self.client.force_login(self.admin)
        self.assertContains(self.client.post(ADMIN_URL, **HTMX), "admin posted")

    def test_anonymous_post(self) -> None:
        """An anonymous POST goes to the login page: 302, or HX-Redirect through htmx."""
        response = self.client.post(ADMIN_URL)
        self.assertEqual(response.status_code, 302)
        response = self.client.post(ADMIN_URL, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertIn("expired=1", response["HX-Redirect"])

    def test_anonymous_answers_vary_on_htmx(self) -> None:
        """The 302 and the HX-Redirect of the same URL carry ``Vary: HX-Request``."""
        for headers in ({}, HTMX):
            with self.subTest(htmx=bool(headers)):
                response = self.client.get(ADMIN_URL, **headers)
                self.assertIn("HX-Request", response["Vary"])

    def test_roles_argument(self) -> None:
        """``as_view(roles=...)`` widens the roles; viewers stay out."""
        url = "/test/lab-users/"
        self.assertEqual(self.get(self.lab_user, htmx=False, url=url).status_code, 200)
        self.assertEqual(self.get(self.viewer, htmx=True, url=url, refused=True).status_code, 403)

    def test_anonymous_full_page(self) -> None:
        """An anonymous visitor is redirected to the login page, back to the page after."""
        response = self.get(None, htmx=False)
        login = resolve_url(settings.LOGIN_URL)
        self.assertRedirects(
            response, f"{login}?next={quote(ADMIN_URL)}", fetch_redirect_response=False
        )

    def test_anonymous_htmx_session_expired(self) -> None:
        """An expired session on htmx gets ``HX-Redirect`` to the login page.

        ``next`` is the page the fragment was loaded from (``HX-Current-URL``).
        """
        response = self.client.get(
            ADMIN_URL, HTTP_HX_CURRENT_URL="http://testserver/labs/?tag=core", **HTMX
        )
        login = resolve_url(settings.LOGIN_URL)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            response["HX-Redirect"], f"{login}?next={quote('/labs/?tag=core')}&expired=1"
        )
        self.assertEqual(response.content, b"")

    def test_anonymous_htmx_tab_goes_back_to_the_tab(self) -> None:
        """A tab clicked after the session expired (``X-Page-URL``, sent by main.js for a
        pushed URL) signs in back to that tab, not to the page it was clicked on."""
        response = self.client.get(
            ADMIN_URL,
            HTTP_HX_CURRENT_URL="http://testserver/labs/5/",
            HTTP_X_PAGE_URL="/labs/5/?tab=nodes",
            **HTMX,
        )
        login = resolve_url(settings.LOGIN_URL)
        self.assertEqual(
            response["HX-Redirect"], f"{login}?next={quote('/labs/5/?tab=nodes')}&expired=1"
        )
        page = self.client.get(response["HX-Redirect"])
        self.assertContains(page, "Your session expired")

    def test_anonymous_htmx_without_current_url(self) -> None:
        """Without ``HX-Current-URL``, ``next`` is the requested URL."""
        response = self.client.get(ADMIN_URL, **HTMX)
        login = resolve_url(settings.LOGIN_URL)
        self.assertEqual(response["HX-Redirect"], f"{login}?next={quote(ADMIN_URL)}&expired=1")


class HomeSessionExpiredTests(TestCase):
    """The home page uses the core ``LoginRequiredMixin`` too."""

    def test_htmx(self) -> None:
        """An anonymous htmx request to ``/`` gets ``HX-Redirect``, not a 302."""
        response = self.client.get("/", **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertTrue(response["HX-Redirect"].startswith(resolve_url(settings.LOGIN_URL)))


class UserHasRoleTests(TestCase):
    """``user_has_role`` reads the role group."""

    def test_roles(self) -> None:
        """Each user matches its own role only; superusers match administrator."""
        viewer = make_user("v", Role.VIEWER)
        root = User.objects.create_superuser("r", password="pw")
        self.assertTrue(user_has_role(viewer, [Role.VIEWER]))
        self.assertFalse(user_has_role(viewer, [Role.ADMINISTRATOR, Role.LAB_USER]))
        self.assertTrue(user_has_role(root, [Role.ADMINISTRATOR]))
        self.assertFalse(user_has_role(root, [Role.VIEWER]))
        self.assertFalse(user_has_role(make_user("n"), [Role.VIEWER]))


class LabReadOnlyMessageTests(TestCase):
    """The 403 of a write action names its cause: the read-only share, or the role."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab shared read-only with a lab user and with a viewer."""
        cls.lab_user = make_user("amine", Role.LAB_USER)
        cls.viewer = make_user("thomas", Role.VIEWER)
        cls.lab = make_lab(make_user("bob", Role.LAB_USER), make_host())
        for user in (cls.lab_user, cls.viewer):
            LabShare.objects.create(lab=cls.lab, user=user, access=LabShare.Access.READ)

    def post_resume(self, user: User, htmx: bool) -> str:
        """POST the resume action of the lab as ``user``; return the 403 body."""
        self.client.force_login(user)
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(f"/labs/{self.lab.pk}/resume", **(HTMX if htmx else {}))
        self.assertEqual(response.status_code, 403)
        return response.content.decode()

    def test_read_only_share(self) -> None:
        """A lab user on a read-only share is sent to the owner, not to an administrator."""
        for htmx in (False, True):
            with self.subTest(htmx=htmx):
                html = self.post_resume(self.lab_user, htmx)
                self.assertIn("Read-only access", html)
                self.assertIn("Ask its owner for write access.", html)
                self.assertNotIn("Your role does not allow", html)

    def test_viewer_role(self) -> None:
        """A viewer is read-only because of the role: the role message stays."""
        for htmx in (False, True):
            with self.subTest(htmx=htmx):
                html = self.post_resume(self.viewer, htmx)
                self.assertIn("Access denied", html)
                self.assertIn("Your role does not allow", html)

    def test_refused_action_keeps_the_page(self) -> None:
        """A refused HTMX POST is not swapped: an error toast names the cause instead.

        The form it came from (a stale tab, its typed text) stays on screen.
        """
        self.client.force_login(self.lab_user)
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(f"/labs/{self.lab.pk}/resume", **HTMX)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response["HX-Reswap"], "none")
        events = json.loads(response["HX-Trigger"])
        notify = events["notify"]
        self.assertEqual(notify["status"], "error")
        # The head of the lab page reloads (live.html listens to lab-access), not its tab.
        self.assertIn("lab-access", events)
        self.assertNotIn("lab-action", events)
        self.assertEqual(
            notify["message"],
            "You can open this lab but not change it, because it is shared with you read-only."
            " Ask its owner for write access.",
        )
        self.assertNotIn(":", notify["message"])

    def test_refused_role_action_toast(self) -> None:
        """A viewer's refused action: the role sentence alone, no title glued with a colon."""
        self.client.force_login(self.viewer)
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(f"/labs/{self.lab.pk}/resume", **HTMX)
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(
            notify["message"],
            "Your role does not allow this page or this action."
            " Ask an administrator if you need it.",
        )


class CoreImportsTests(SimpleTestCase):
    """``apps.core.mixins`` does not load the labs app at import time (core is below it)."""

    def test_no_module_level_labs_import(self) -> None:
        """Every ``apps.labs`` import of the module is inside a function."""
        tree = ast.parse(Path(mixins.__file__).read_text())
        top = [
            node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.module
        ]
        self.assertFalse([name for name in top if name.startswith("apps.labs")])
