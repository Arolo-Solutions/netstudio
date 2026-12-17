"""Tests of the core middleware.

``StripNulQueryMiddleware``: a NUL in a search or filter never ends in a 500.
``NoStoreForUsersMiddleware``: pages of a signed-in user are never cached.
``RequestIdMiddleware``: a request id on every log line.
"""

import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from apps.accounts.roles import Role
from apps.core.logfilters import RequestIdFilter, request_id
from apps.core.middleware import (
    NoStoreForUsersMiddleware,
    RequestIdMiddleware,
    StripNulQueryMiddleware,
)
from apps.labs.tests.helpers import make_user


def _seen(request: HttpRequest) -> HttpResponse:
    """Echo the query parameters the view receives."""
    return HttpResponse(repr(sorted(request.GET.lists())))


class StripNulQueryUnitTests(SimpleTestCase):
    """The middleware cleans keys and values, and leaves clean requests alone."""

    def test_nul_removed(self) -> None:
        """NUL goes from values and keys; repeated values are kept."""
        request = RequestFactory().get("/?q=a%00b&t%00ag=x&tag=y&tag=%00")
        response = StripNulQueryMiddleware(_seen)(request)
        self.assertEqual(response.content.decode(), "[('q', ['ab']), ('tag', ['x', 'y', ''])]")
        self.assertFalse(request.GET._mutable)

    def test_clean_query_untouched(self) -> None:
        """Without NUL, ``request.GET`` is the original object."""
        request = RequestFactory().get("/?q=leaf")
        original = request.GET
        StripNulQueryMiddleware(_seen)(request)
        self.assertIs(request.GET, original)


class NulInListViewsTests(TestCase):
    """The list views of the report answer 200 to a NUL in their search or filter."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, who can open every list."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def test_list_views(self) -> None:
        """``q``, ``tag`` and ``vendor`` with a NUL do not reach PostgreSQL."""
        self.client.force_login(self.admin)
        urls = (
            "/?q=%00",
            "/?tag=%00",
            "/hosts/?q=%00",
            "/images/?q=%00",
            "/activity/?q=%00",
            "/templates/?q=%00",
            "/templates/?vendor=%00",
        )
        for url in urls:
            for headers in ({}, {"HX-Request": "true"}):
                with self.subTest(url=url, htmx=bool(headers)):
                    self.assertEqual(self.client.get(url, headers=headers).status_code, 200)


class NoStoreForUsersTests(TestCase):
    """A signed-in user's pages carry ``Cache-Control: no-store``, so Back shows no stale page."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab user and an administrator."""
        cls.user = make_user("bob", Role.LAB_USER)
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def assert_no_store(self, response: HttpResponse) -> None:
        """The response forbids any cache."""
        cache_control = response.get("Cache-Control", "")
        for directive in ("no-store", "no-cache", "private"):
            self.assertIn(directive, cache_control)

    def test_pages_of_a_signed_in_user(self) -> None:
        """Full pages and HTMX fragments, lab list and admin pages alike."""
        self.client.force_login(self.admin)
        for url in ("/", "/teams/", "/teams/?tab=users", "/hosts/", "/activity/"):
            for headers in ({}, {"HX-Request": "true"}):
                with self.subTest(url=url, htmx=bool(headers)):
                    response = self.client.get(url, headers=headers)
                    self.assertEqual(response.status_code, 200)
                    self.assert_no_store(response)

    def test_refusals_too(self) -> None:
        """A 403 or a 404 served to a signed-in user is not cached either."""
        self.client.force_login(self.user)
        self.assert_no_store(self.client.get("/teams/"))
        self.assert_no_store(self.client.get("/labs/999999/"))

    def test_anonymous_untouched(self) -> None:
        """The login page of an anonymous visitor keeps Django's default headers."""
        self.assertFalse(self.client.get("/login/").has_header("Cache-Control"))

    def test_own_cache_control_kept(self) -> None:
        """A view that sets its own ``Cache-Control`` keeps it."""
        request = RequestFactory().get("/")
        request.user = self.user

        def view(request: HttpRequest) -> HttpResponse:
            response = HttpResponse("x")
            response["Cache-Control"] = "max-age=60"
            return response

        response = NoStoreForUsersMiddleware(view)(request)
        self.assertEqual(response["Cache-Control"], "max-age=60")


class RequestIdTests(TestCase):
    """Each request runs under its own id, logged and returned in ``X-Request-ID``."""

    def test_id_while_the_request_runs(self) -> None:
        """The view sees the id and the header gives it back; a new request, a new id."""
        seen = []

        def view(request: HttpRequest) -> HttpResponse:
            seen.append((request.request_id, request_id.get()))
            return HttpResponse()

        first = RequestIdMiddleware(view)(RequestFactory().get("/"))
        second = RequestIdMiddleware(view)(RequestFactory().get("/"))
        self.assertEqual(seen[0], (first["X-Request-ID"], first["X-Request-ID"]))
        self.assertRegex(first["X-Request-ID"], r"^[0-9a-f]{12}$")
        self.assertNotEqual(first["X-Request-ID"], second["X-Request-ID"])

    def test_reset_once_the_response_is_sent(self) -> None:
        """After a full request (``request_finished``), lines are back to ``-``."""
        self.client.get("/health/")
        self.assertEqual(request_id.get(), "-")

    def test_log_line_carries_the_id(self) -> None:
        """A line logged while serving a page has the request id in its formatted text."""
        handler = logging.Handler()
        lines: list[str] = []
        handler.emit = lambda record: lines.append(handler.format(record))
        handler.setFormatter(logging.Formatter(settings.LOGGING["formatters"]["plain"]["format"]))
        handler.addFilter(RequestIdFilter())
        logger = logging.getLogger("django.request")
        logger.addHandler(handler)
        try:
            response = self.client.get("/no-such-page/")
        finally:
            logger.removeHandler(handler)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(lines)
        self.assertIn(f"[{response['X-Request-ID']}] django.request", lines[0])
