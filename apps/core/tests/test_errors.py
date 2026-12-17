"""Tests of the 404 and 500 pages (``base_error.html``) and of the 403 page, in the shell."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings


@override_settings(ROOT_URLCONF="apps.core.tests.urls", DEBUG=False)
class ErrorPageTests(TestCase):
    """Errors render the NetStudio pages, without the rail."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create a user."""
        cls.user = get_user_model().objects.create_user(username="bob", password="pw")

    def setUp(self) -> None:
        """Sign the user in."""
        self.client.force_login(self.user)

    def assert_error_page(self, html: str, code: str, heading: str) -> None:
        """Check the common parts of an error page."""
        self.assertIn(f'<div class="ns-error__code">{code}</div>', html)
        self.assertIn(f"<h1>{heading}</h1>", html)
        self.assertIn('href="/"', html)
        self.assertIn('<symbol id="i-home"', html)
        self.assertNotIn("ar-rail", html)

    def test_404(self) -> None:
        """An unknown URL renders the 404 page."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.get("/no-such-page/")
        self.assertEqual(response.status_code, 404)
        self.assert_error_page(response.content.decode(), "404", "Page not found")

    def test_403(self) -> None:
        """A PermissionDenied renders the 403 page."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.get("/test/forbidden/")
        self.assertEqual(response.status_code, 403)
        html = response.content.decode()
        # Inside the shell, as the book's "No permission" state.
        self.assertIn("ar-rail", html)
        self.assertIn("<h2>No permission</h2>", html)
        self.assertIn("<h3>Access denied</h3>", html)
        self.assertIn('<symbol id="i-lock"', html)
        self.assertNotIn("ns-error__code", html)

    def test_500(self) -> None:
        """An unhandled exception renders the 500 page."""
        self.client.raise_request_exception = False
        with self.assertLogs("django.request", level="ERROR"):
            response = self.client.get("/test/crash/")
        self.assertEqual(response.status_code, 500)
        self.assert_error_page(response.content.decode(), "500", "Something went wrong")
