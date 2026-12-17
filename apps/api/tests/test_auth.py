"""Authentication, scope, rate limits and error envelope of the public API."""

from datetime import timedelta
from unittest import mock

import time_machine
from django.test import override_settings
from django.utils import timezone

from apps.api.models import ApiToken
from apps.api.tests.fixtures import ApiFixture
from apps.api.tests.helpers import ApiClient, make_token


class AuthTests(ApiFixture):
    """Bearer tokens only; 401 carries ``WWW-Authenticate``."""

    def setUp(self) -> None:
        """Stop the clock of the limits: a minute that ends during a test starts a new count."""
        super().setUp()
        clock = mock.patch("apps.daemonapi.services.ratelimit.time")
        clock.start().time.return_value = 1_000_030.0
        self.addCleanup(clock.stop)

    def test_no_token(self) -> None:
        """No header: 401 with the error envelope and WWW-Authenticate."""
        response = ApiClient(None).get("me")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], 'Bearer realm="netstudio"')
        self.assertEqual(response.json()["error"]["code"], "unauthorized")

    def test_session_is_not_accepted(self) -> None:
        """A signed-in browser session does not authenticate the API (no CSRF exposure)."""
        client = ApiClient(None)
        client.client.force_login(self.root)
        self.assertEqual(client.get("labs").status_code, 401)
        self.assertEqual(client.post("labs", {"name": "x", "host": self.host.pk}).status_code, 401)

    def test_me(self) -> None:
        """``GET /me``: the user, the role and the token, never its value or hash."""
        response = self.api().get("me")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["user"]["username"], "alice")
        self.assertEqual(data["role"], "lab_user")
        self.assertEqual(data["token"]["scope"], "write")
        self.assertNotIn(self.tokens["user"], response.content.decode())
        self.assertNotIn("hash", response.content.decode())

    def test_expired_and_revoked(self) -> None:
        """An expired or revoked token is a 401."""
        with time_machine.travel(timezone.now() + timedelta(days=31)):
            self.assertEqual(self.api().get("me").status_code, 401)
        ApiToken.objects.filter(user=self.user).update(revoked_at=timezone.now())
        self.assertEqual(self.api().get("me").status_code, 401)

    def test_read_token_refuses_writes(self) -> None:
        """A read token reads, and gets 403 read_only_token on any write method."""
        client = self.api("reader")
        self.assertEqual(client.get(self.lab_path()).status_code, 200)
        for method, path in (
            ("post", "labs"),
            ("patch", self.lab_path()),
            ("delete", self.lab_path()),
            ("put", self.lab_path("/topology")),
            ("post", self.lab_path("/start")),
        ):
            with self.subTest(method=method, path=path):
                response = client.call(method, path, {})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"]["code"], "read_only_token")

    def test_unknown_method(self) -> None:
        """A method the endpoint does not take: 405 in the envelope, with Allow."""
        response = self.api().call("delete", "me")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()["error"]["code"], "method_not_allowed")
        self.assertIn("GET", response["Allow"])

    def test_bad_json(self) -> None:
        """A body that is not a JSON object: 400."""
        for body in ("{", "[1]"):
            with self.subTest(body=body):
                response = self.api().call("post", "labs", body)
                self.assertEqual(response.status_code, 400)

    def test_server_error_hides_the_traceback(self) -> None:
        """An unexpected exception is a 500 with the request id, no traceback."""
        with (
            mock.patch("apps.api.views.rest.me", side_effect=RuntimeError("secret detail")),
            self.assertLogs("apps.api.views.base", "ERROR"),
        ):
            response = self.api().get("me")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret detail", response.content.decode())
        self.assertNotIn("Traceback", response.content.decode())

    @override_settings(API_RATE_LIMIT_PER_TOKEN=2)
    def test_rate_limit_per_token(self) -> None:
        """Over the per-token limit: 429 with Retry-After."""
        from django.core.cache import cache

        cache.clear()
        client = self.api()
        self.assertEqual(client.get("me").status_code, 200)
        self.assertEqual(client.get("me").status_code, 200)
        response = client.get("me")
        self.assertEqual(response.status_code, 429)
        self.assertTrue(int(response["Retry-After"]) >= 1)
        self.assertEqual(self.api("bob").get("me").status_code, 200)

    @override_settings(API_RATE_LIMIT_PER_USER=2)
    def test_rate_limit_per_user(self) -> None:
        """The tokens of one user share a limit on top of their own."""
        from django.core.cache import cache

        cache.clear()
        other = ApiClient(make_token(self.user, name="second"))
        self.assertEqual(self.api().get("me").status_code, 200)
        self.assertEqual(other.get("me").status_code, 200)
        self.assertEqual(other.get("me").status_code, 429)
        self.assertEqual(self.api("bob").get("me").status_code, 200)
        cache.clear()

    @override_settings(API_RATE_LIMIT_AUTH_FAILURES=2)
    def test_rate_limit_auth_failures(self) -> None:
        """Two refused calls from an address: the next call gets 429, even a valid one."""
        from django.core.cache import cache

        cache.clear()
        bad = ApiClient("nst_wrong")
        self.assertEqual(bad.get("me").status_code, 401)
        self.assertEqual(bad.get("me").status_code, 401)
        self.assertEqual(bad.get("me").status_code, 429)
        self.assertEqual(self.api().get("me").status_code, 429)
        cache.clear()


class OpenApiTests(ApiFixture):
    """``/api/v1/openapi.json`` is public and lists every endpoint."""

    def test_public(self) -> None:
        """No token needed: the document holds no data."""
        response = ApiClient(None).get("openapi.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["openapi"], "3.1.0")
