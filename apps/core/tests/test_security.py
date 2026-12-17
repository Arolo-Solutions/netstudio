"""Security pass over every URL.

The permissions matrix and CSRF are checked on the URL configuration itself, so a view added
later without an access mixin, or a write view open to read-only users, fails here:

- every view is behind ``LoginRequiredMixin`` (or one of its subclasses), is a daemon API view
  (credential checked by ``DaemonView``), or is in the short list of public views;
- an anonymous request to a protected view is sent to the login page;
- a viewer with a read share gets 403 on every write view of the lab, a lab user gets 403 on
  every administrator view;
- every unsafe method (POST, PUT, PATCH, DELETE) needs the CSRF token, except the daemon API
  (no session cookie: bearer credential) and the public API and MCP server (bearer API
  token), which never accept the session: a signed-in browser gets 401 there.
"""

import re
from collections.abc import Iterator

from django.conf import settings
from django.test import Client, TestCase
from django.urls import URLPattern, URLResolver, get_resolver

from apps.accounts.roles import Role
from apps.api.views.base import ApiView
from apps.api.views.mcp import McpView
from apps.core.mixins import LabAccessMixin, LoginRequiredMixin, RoleRequiredMixin
from apps.daemonapi.views.base import DaemonView
from apps.labs.models import LabShare
from apps.labs.services.access import Access
from apps.labs.tests.helpers import make_host, make_lab, make_user

#: Views open without a session, on purpose: health check, sign-in and sign-out,
#: daemon installer files (public) and the OIDC flow.
PUBLIC_VIEWS = {
    "apps.core.views.health.health",
    "apps.accounts.views.auth.LoginView",
    "apps.accounts.views.auth.LogoutView",
    "apps.accounts.views.auth.SSOStartView",
    "mozilla_django_oidc.views.OIDCAuthenticationCallbackView",
    "apps.daemonapi.views.install.InstallScriptView",
    "apps.daemonapi.views.install.SystemdUnitView",
    "apps.daemonapi.views.install.DaemonBinaryView",
    # The OpenAPI document of the public API: it describes the API and holds no data.
    "apps.api.views.openapi.OpenApiView",
    *settings.EDITION.public_views,
}
#: Views authenticated by a bearer API token, never by the session.
TOKEN_VIEWS = (ApiView, McpView)
UNSAFE = ("post", "put", "patch", "delete")
_PARAM = re.compile(r"<(?:(?P<converter>\w+):)?(?P<name>\w+)>")


def _walk(patterns, prefix: str = "") -> Iterator[tuple[str, URLPattern]]:
    """Yield ``(route, pattern)`` for every URL pattern, with the route of its parents."""
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + str(pattern.pattern))
        else:
            yield prefix + str(pattern.pattern), pattern


def _name(callback) -> str:
    """Return the dotted name of a view callback (its class for a class-based view)."""
    view = getattr(callback, "view_class", callback)
    return f"{view.__module__}.{view.__qualname__}"


def _methods(view_class) -> list[str]:
    """Return the HTTP methods ``view_class`` answers (``options`` left out)."""
    return [m for m in view_class.http_method_names if m != "options" and hasattr(view_class, m)]


class SecurityMatrixTests(TestCase):
    """Access and CSRF over the whole URL configuration."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a lab user owning a lab, and a viewer with a read share on it."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.owner = make_user("owner", Role.LAB_USER)
        cls.lab_user = make_user("other", Role.LAB_USER)
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.lab = make_lab(cls.owner, make_host())
        LabShare.objects.create(lab=cls.lab, user=cls.viewer, access=Access.READ)
        LabShare.objects.create(lab=cls.lab, user=cls.lab_user, access=Access.READ)

    def routes(self) -> list[tuple[str, URLPattern]]:
        """Return every ``(route, pattern)`` of the project."""
        return list(_walk(get_resolver().url_patterns))

    def url(self, route: str) -> str:
        """Return a URL for ``route``: the lab of the fixture, 1 for other ids."""

        def value(match: re.Match) -> str:
            if match["name"] == "lab_id":
                return str(self.lab.pk)
            return "1" if match["converter"] == "int" else "x"

        return "/" + _PARAM.sub(value, route)

    def class_views(self, base: type) -> list[tuple[str, type]]:
        """Return ``(url, view class)`` of the routes whose view subclasses ``base``."""
        found = []
        for route, pattern in self.routes():
            view = getattr(pattern.callback, "view_class", None)
            if view is not None and issubclass(view, base):
                found.append((self.url(route), view))
        return found

    def test_every_view_is_protected(self) -> None:
        """No view is public by accident."""
        for route, pattern in self.routes():
            view = getattr(pattern.callback, "view_class", None)
            with self.subTest(route=route):
                if view is not None and issubclass(view, DaemonView):
                    # agent/v1/: the same views under the name before the rename (2026-11-03).
                    self.assertTrue(route.startswith(("daemon/v1/", "agent/v1/")))
                elif view is not None and issubclass(view, TOKEN_VIEWS):
                    self.assertTrue(route.startswith(("api/v1/", "mcp")))
                elif view is not None and issubclass(view, LoginRequiredMixin):
                    continue
                else:
                    self.assertIn(_name(pattern.callback), PUBLIC_VIEWS)

    def test_daemon_views_need_a_credential(self) -> None:
        """Only enrollment is open in the daemon API; its token is the authentication."""
        public = {view.__name__ for _, view in self.class_views(DaemonView) if view.public}
        self.assertEqual(public, {"EnrollView"})

    def test_anonymous_goes_to_login(self) -> None:
        """Every protected view sends an anonymous visitor to the login page."""
        client = Client()
        for url, view in self.class_views(LoginRequiredMixin):
            for method in _methods(view):
                with self.subTest(url=url, method=method):
                    response = client.generic(method.upper(), url)
                    self.assertEqual(response.status_code, 302)
                    self.assertTrue(response["Location"].startswith("/login/"))

    def test_read_share_cannot_write(self) -> None:
        """A viewer, and a lab user with a read share, get 403 on every write view of a lab."""
        writes = [(u, v) for u, v in self.class_views(LabAccessMixin) if v.access == Access.WRITE]
        self.assertGreater(len(writes), 30)
        for user in (self.viewer, self.lab_user):
            self.client.force_login(user)
            with self.assertLogs("django.request", level="WARNING"):
                for url, view in writes:
                    for method in _methods(view):
                        with self.subTest(user=user.username, url=url, method=method):
                            response = self.client.generic(method.upper(), url)
                            self.assertEqual(response.status_code, 403)

    def test_viewer_reads(self) -> None:
        """A viewer with a read share opens the lab page (the share itself works)."""
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(f"/labs/{self.lab.pk}/").status_code, 200)

    def test_no_share_hides_the_lab(self) -> None:
        """Without any share, every view of the lab answers 404 (the lab is not revealed)."""
        stranger = make_user("stranger", Role.LAB_USER)
        self.client.force_login(stranger)
        with self.assertLogs("django.request", level="WARNING"):
            for url, view in self.class_views(LabAccessMixin):
                for method in _methods(view):
                    with self.subTest(url=url, method=method):
                        response = self.client.generic(method.upper(), url)
                        self.assertEqual(response.status_code, 404)

    def test_admin_pages_refuse_other_roles(self) -> None:
        """Lab users and viewers get 403 on every administrator view."""
        admin_views = [
            (url, view)
            for url, view in self.class_views(RoleRequiredMixin)
            if Role.ADMINISTRATOR in view.roles and Role.LAB_USER not in view.roles
        ]
        self.assertGreater(len(admin_views), 30)
        for user in (self.lab_user, self.viewer):
            self.client.force_login(user)
            with self.assertLogs("django.request", level="WARNING"):
                for url, view in admin_views:
                    for method in _methods(view):
                        with self.subTest(user=user.username, url=url, method=method):
                            response = self.client.generic(method.upper(), url)
                            self.assertEqual(response.status_code, 403)

    def test_viewer_cannot_create_labs(self) -> None:
        """The lab creation views are for administrators and lab users only."""
        creators = [
            url for url, view in self.class_views(RoleRequiredMixin) if Role.LAB_USER in view.roles
        ]
        self.assertTrue(creators)
        self.client.force_login(self.viewer)
        with self.assertLogs("django.request", level="WARNING"):
            for url in creators:
                with self.subTest(url=url):
                    self.assertEqual(self.client.post(url).status_code, 403)

    def test_unsafe_methods_need_csrf(self) -> None:
        """Every POST, PUT, PATCH and DELETE outside the daemon API needs the CSRF token."""
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        checked = 0
        with self.assertLogs("django.security.csrf", level="WARNING"):
            for route, pattern in self.routes():
                view = getattr(pattern.callback, "view_class", None)
                if view is None or issubclass(view, (DaemonView, *TOKEN_VIEWS)):
                    continue
                if _name(view) in settings.EDITION.cross_site_views:
                    continue
                for method in (m for m in _methods(view) if m in UNSAFE):
                    with self.subTest(route=route, method=method):
                        response = client.generic(method.upper(), self.url(route), b"{}")
                        self.assertEqual(response.status_code, 403)
                        checked += 1
        self.assertGreater(checked, 60)

    def test_token_views_refuse_the_session(self) -> None:
        """A signed-in administrator without an API token gets 401 on every method of the
        public API and the MCP server (bearer token only: no CSRF exposure)."""
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        checked = 0
        for route, pattern in self.routes():
            view = getattr(pattern.callback, "view_class", None)
            if view is None or not issubclass(view, TOKEN_VIEWS):
                continue
            methods = ["post"] if view is McpView else _methods(view)
            for method in methods:
                with self.subTest(route=route, method=method):
                    response = client.generic(method.upper(), self.url(route), b"{}")
                    self.assertEqual(response.status_code, 401)
                    checked += 1
        self.assertGreater(checked, 40)

    def test_json_endpoint_with_token(self) -> None:
        """The studio sends the token in ``X-CSRFToken``: the topology PUT then goes through."""
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        client.get(f"/labs/{self.lab.pk}/")
        token = client.cookies["csrftoken"].value
        response = client.put(
            f"/labs/{self.lab.pk}/topology",
            b"{}",
            content_type="application/json",
            headers={"X-CSRFToken": token},
        )
        self.assertNotEqual(response.status_code, 403)

    def test_daemon_api_is_csrf_exempt(self) -> None:
        """Daemon calls carry no session cookie: CSRF does not apply, the credential does."""
        client = Client(enforce_csrf_checks=True)
        response = client.post("/daemon/v1/heartbeat", b"{}", content_type="application/json")
        self.assertEqual(response.status_code, 401)
