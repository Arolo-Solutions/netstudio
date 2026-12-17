"""Tests of the ``/health/`` endpoint."""

from unittest import mock

from django.db import OperationalError
from django.test import TestCase
from django.urls import reverse


class HealthViewTests(TestCase):
    """The health check answers without a session and reports the database state."""

    def test_url(self) -> None:
        """The view is served at ``/health/``."""
        self.assertEqual(reverse("core:health"), "/health/")

    def test_ok(self) -> None:
        """With a working database the endpoint returns 200 and is not cached."""
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "database": "ok"})
        self.assertIn("no-cache", response["Cache-Control"])

    def test_database_down(self) -> None:
        """When the database fails the endpoint returns 503."""
        with (
            mock.patch("apps.core.views.health.connection.cursor", side_effect=OperationalError),
            self.assertLogs("apps.core.views.health", level="ERROR"),
            self.assertLogs("django.request", level="ERROR"),
        ):
            response = self.client.get("/health/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "error")

    def test_post_refused(self) -> None:
        """Only GET (and HEAD) are allowed."""
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post("/health/")
        self.assertEqual(response.status_code, 405)
