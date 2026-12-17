"""Tests of the shell: ``base.html`` rendered around the home page."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.shortcuts import resolve_url
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.roles import Role
from apps.accounts.services import set_role
from apps.labs.models import LabShare
from apps.labs.tests.helpers import make_host, make_lab, make_user

STYLESHEETS = (
    "css/arolo-fonts.css",
    "css/bootstrap.css",
    "css/arolo-ui.css",
    "css/arolo-shell.css",
    "css/app.css",
)


class ShellTests(TestCase):
    """The home page renders inside the shell for a signed-in user."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a user."""
        cls.user = get_user_model().objects.create_user(
            username="alice",
            password="pw",
            email="alice@example.com",
            first_name="Alice",
            last_name="Martin",
        )

    def setUp(self) -> None:
        """Sign the user in."""
        self.client.force_login(self.user)

    def get_home(self) -> str:
        """Return the HTML of the home page."""
        response = self.client.get(reverse("core:home"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_login_required(self) -> None:
        """An anonymous visitor is sent to the login page."""
        self.client.logout()
        response = self.client.get(reverse("core:home"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(resolve_url(settings.LOGIN_URL)))

    def test_rail_and_topbar(self) -> None:
        """The page has the rail, the topbar, the crumb and the dark mode toggle."""
        html = self.get_home()
        self.assertIn('<aside class="ar-rail">', html)
        self.assertIn('<header class="ar-topbar">', html)
        self.assertIn('<span class="cur">Labs</span>', html)
        self.assertIn("data-theme-toggle", html)
        self.assertIn('<use href="#i-moon"/>', html)
        self.assertIn('<use href="#i-sun"/>', html)

    def test_menu(self) -> None:
        """Labs is the active entry; every admin entry links to its page (Teams included)."""
        set_role(self.user, Role.ADMINISTRATOR)
        html = self.get_home()
        self.assertIn(
            f'<a class="ar-rail__link is-active" href="{reverse("core:home")}" '
            'aria-current="page">',
            html,
        )
        for label in ("Hosts", "Images", "Templates", "Teams", "Activity", "Settings"):
            self.assertIn(f"<span>{label}</span>", html)
        self.assertNotIn("is-disabled", html)
        self.assertIn(f'<a class="ar-rail__link" href="{reverse("accounts:teams")}">', html)
        self.assertIn('<div class="ar-rail__group">Infrastructure</div>', html)
        self.assertIn('<div class="ar-rail__group">Administration</div>', html)

    def test_labs_count(self) -> None:
        """The Labs entry counts the labs the user can read."""
        set_role(self.user, Role.LAB_USER)
        other = make_user("bob")
        host = make_host()
        make_lab(self.user, host, name="mine")
        shared = make_lab(other, host, name="shared")
        make_lab(other, host, name="hidden")
        LabShare.objects.create(lab=shared, user=self.user, access=LabShare.Access.READ)
        html = self.get_home()
        self.assertIn(
            '<span>Labs</span><span class="ar-rail__count" id="rail-count-labs">2</span>', html
        )
        set_role(self.user, Role.ADMINISTRATOR)
        self.assertIn(
            '<span>Labs</span><span class="ar-rail__count" id="rail-count-labs">3</span>',
            self.get_home(),
        )
        self.assertEqual(self.get_home().count("ar-rail__count"), 1)

    def test_menu_hides_admin_entries(self) -> None:
        """Lab users, viewers and users without a role see only Labs."""
        for role in (Role.LAB_USER, Role.VIEWER, None):
            with self.subTest(role=role):
                if role:
                    set_role(self.user, role)
                html = self.get_home()
                self.assertIn("<span>Labs</span>", html)
                for label in ("Hosts", "Images", "Templates", "Teams", "Activity", "Settings"):
                    self.assertNotIn(f"<span>{label}</span>", html)
                self.assertNotIn("Infrastructure", html)
                self.assertNotIn("Administration", html)

    def test_user_menu(self) -> None:
        """The rail shows the signed-in user with their initials."""
        html = self.get_home()
        self.assertIn('<span class="avatar">AM</span>', html)
        self.assertIn("Alice Martin<small>alice@example.com</small>", html)

    def test_sign_out_is_a_menu_link(self) -> None:
        """Sign out is an ``a`` of the rail menu (the book styles it) posting the form."""
        html = self.get_home()
        self.assertIn('<form id="ns-logout" method="post" action="/logout/" hidden>', html)
        self.assertIn(
            '<a href="/logout/" role="button" '
            '_="on click halt the event then call #ns-logout.requestSubmit()">',
            html,
        )
        css = (settings.BASE_DIR / "static/css/app.css").read_text()
        self.assertNotIn("rgba(255, 255, 255", css)

    def test_sprites_inlined_once(self) -> None:
        """Both sprites are inlined once, hidden, and hold the icons of the rail."""
        html = self.get_home()
        self.assertEqual(html.count('<svg class="ns-sprite" aria-hidden="true"'), 2)
        self.assertEqual(html.count('<symbol id="i-flask"'), 1)
        self.assertIn('<symbol id="i-cable"', html)
        self.assertNotIn("<!--", html)

    def test_containers_and_csrf(self) -> None:
        """Modal and toast containers are present; htmx sends the CSRF token."""
        html = self.get_home()
        self.assertIn('<div id="modal-container"></div>', html)
        # A skip link, first in the page, to the main content.
        self.assertIn('<a class="visually-hidden-focusable ns-skip" href="#main">', html)
        self.assertIn('<main class="ar-main" id="main" tabindex="-1">', html)
        self.assertIn('id="notify-container"', html)
        self.assertIn('<template id="toast-template">', html)
        self.assertIn('hx-headers=\'{"X-CSRFToken": "', html)

    def test_assets_in_order(self) -> None:
        """Stylesheets load in the expected order, after the theme script; all files exist."""
        html = self.get_home()
        positions = [html.index(f'href="/static/{path}"') for path in STYLESHEETS]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(html.index("/static/js/theme.js"), positions[0])
        scripts = ("libs/htmx-2.0.7.min.js", "libs/_hyperscript-0.9.14.min.js", "js/main.js")
        for path in (*STYLESHEETS, *scripts, "js/theme.js"):
            self.assertIn(f"/static/{path}", html)
            self.assertIsNotNone(finders.find(path), path)

    @override_settings(ROOT_URLCONF="apps.core.tests.urls")
    def test_messages_as_toasts(self) -> None:
        """Django messages render as toasts, failures with the cross icon."""
        html = self.client.get("/test/messages/").content.decode()
        container = html[html.index('id="notify-container"') : html.index("toast-template")]
        self.assertIn('<span class="ns-toast__text">Lab saved</span>', container)
        self.assertIn('<span class="ok bad">', container)
        self.assertIn('<span class="ns-toast__text">Start failed</span>', container)
