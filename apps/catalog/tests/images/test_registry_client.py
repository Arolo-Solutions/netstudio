"""Tests of the registry connection test with a mocked registry.

Every request goes to an ``httpx.MockTransport``: no test reaches the network.
"""

import base64
from unittest import mock

import httpx
from django.test import SimpleTestCase, TestCase

from apps.catalog.images.services import registry as client
from apps.catalog.models import Registry
from apps.catalog.tests.images.factories import make_registry

REALM = "https://auth.example.com/token"
BEARER = f'Bearer realm="{REALM}",service="registry.example.com"'


def fake_registry(
    challenge: str = BEARER,
    user: str = "pull",
    password: str = "s3cret",
    anonymous_ok: bool = True,
    seen: list | None = None,
):
    """Build a MockTransport that behaves like a registry with ``challenge`` auth."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        auth = request.headers.get("Authorization", "")
        expected_basic = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        if str(request.url).startswith(REALM):
            if auth == expected_basic:
                return httpx.Response(200, json={"token": "good"})
            if not auth and anonymous_ok:
                return httpx.Response(200, json={"token": "anon"})
            return httpx.Response(401)
        if request.url.path == "/v2/":
            if auth in ("Bearer good", expected_basic) or (anonymous_ok and auth == "Bearer anon"):
                return httpx.Response(200, json={})
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class CheckConnectionTests(SimpleTestCase):
    """``check_connection`` against the auth schemes of real registries."""

    def check(self, transport, auth="token", username="pull", secret="s3cret"):
        """Run the test through ``transport``."""
        with mock.patch.object(client, "TRANSPORT", transport):
            return client.check_connection("registry.example.com", auth, username, secret)

    def test_bearer_with_credentials(self) -> None:
        """Token auth: the realm gets the credentials, /v2/ accepts the token."""
        seen = []
        result = self.check(fake_registry(seen=seen))
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "Registry answered and accepted the credentials.")
        self.assertEqual(seen[0].url, "https://registry.example.com/v2/")
        self.assertEqual(seen[1].url.params["service"], "registry.example.com")

    def test_bearer_plain_http_realm_refused(self) -> None:
        """Credentials never go to a plain-http token realm: clear error, no realm request."""
        seen = []
        challenge = 'Bearer realm="http://auth.example.com/token",service="registry.example.com"'
        result = self.check(fake_registry(challenge=challenge, seen=seen))
        self.assertFalse(result.ok)
        self.assertEqual(
            result.message, "The token server auth.example.com is not HTTPS: credentials not sent."
        )
        self.assertEqual([request.url.path for request in seen], ["/v2/"])

    def test_bearer_anonymous(self) -> None:
        """Docker Hub style: anonymous token, then /v2/ answers."""
        result = self.check(fake_registry(), auth=Registry.Auth.ANONYMOUS, username="", secret="")
        self.assertTrue(result.ok)
        self.assertIn("anonymous", result.message)

    def test_bearer_login_refused(self) -> None:
        """Wrong token: the realm answers 401."""
        result = self.check(fake_registry(), secret="wrong")
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "Login refused by registry.example.com")
        self.assertNotIn("wrong", result.message)

    def test_bearer_anonymous_without_unscoped_token(self) -> None:
        """GHCR, GitLab: no anonymous token for /v2/ itself, yet public images pull.

        The Bearer challenge proves the registry answers: an anonymous registry passes the
        test without asking the realm for a token (regression: was "requires credentials").
        """
        seen = []
        result = self.check(
            fake_registry(anonymous_ok=False, seen=seen),
            auth=Registry.Auth.ANONYMOUS,
            username="",
            secret="",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "Registry answered, anonymous access to public images.")
        self.assertEqual([request.url.path for request in seen], ["/v2/"])

    def test_anonymous_private_without_challenge(self) -> None:
        """A registry that refuses anonymous access without a Bearer challenge needs credentials."""
        transport = httpx.MockTransport(lambda request: httpx.Response(403))
        result = self.check(transport, auth=Registry.Auth.ANONYMOUS, username="", secret="")
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "registry.example.com requires credentials")

    def test_basic(self) -> None:
        """Basic auth registries get the credentials on /v2/."""
        transport = fake_registry(challenge='Basic realm="Registry"', anonymous_ok=False)
        self.assertTrue(self.check(transport, auth=Registry.Auth.BASIC).ok)
        refused = self.check(transport, auth=Registry.Auth.BASIC, secret="nope")
        self.assertEqual(refused.message, "Login refused by registry.example.com")

    def test_basic_anonymous(self) -> None:
        """A basic auth registry tested anonymously requires credentials."""
        transport = fake_registry(challenge='Basic realm="Registry"', anonymous_ok=False)
        result = self.check(transport, auth=Registry.Auth.ANONYMOUS, username="", secret="")
        self.assertEqual(result.message, "registry.example.com requires credentials")

    def test_open_registry(self) -> None:
        """A registry without auth answers 200 at once."""
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        result = self.check(transport, auth=Registry.Auth.ANONYMOUS, username="", secret="")
        self.assertTrue(result.ok)

    def test_not_a_registry(self) -> None:
        """A web server without /v2/ is reported as such."""
        transport = httpx.MockTransport(lambda request: httpx.Response(404))
        self.assertIn("not a Docker registry", self.check(transport).message)

    def test_connection_error(self) -> None:
        """An unreachable host gives a clear message."""

        def refuse(request):
            raise httpx.ConnectError("refused", request=request)

        result = self.check(httpx.MockTransport(refuse))
        self.assertEqual(result.message, "Cannot connect to registry.example.com")

    def test_timeout(self) -> None:
        """A registry that does not answer in time."""

        def hang(request):
            raise httpx.ReadTimeout("slow", request=request)

        self.assertIn("No answer", self.check(httpx.MockTransport(hang)).message)

    def test_bad_token_answer(self) -> None:
        """A realm answering garbage is an unexpected answer, not a crash."""

        def handler(request):
            if str(request.url).startswith(REALM):
                return httpx.Response(200, text="not json")
            return httpx.Response(401, headers={"WWW-Authenticate": BEARER})

        result = self.check(httpx.MockTransport(handler))
        self.assertEqual(result.message, "Unexpected answer from registry.example.com")

    def test_token_endpoint_rate_limited(self) -> None:
        """A realm answering 429 (quay.io under load) says so, not "Unexpected answer"."""

        def handler(request):
            if str(request.url).startswith(REALM):
                return httpx.Response(429)
            return httpx.Response(401, headers={"WWW-Authenticate": BEARER})

        result = self.check(httpx.MockTransport(handler))
        self.assertFalse(result.ok)
        self.assertEqual(
            result.message,
            "registry.example.com is limiting requests (HTTP 429), try again later",
        )

    def test_token_endpoint_server_error(self) -> None:
        """A realm answering 503 reports its status."""

        def handler(request):
            if str(request.url).startswith(REALM):
                return httpx.Response(503)
            return httpx.Response(401, headers={"WWW-Authenticate": BEARER})

        result = self.check(httpx.MockTransport(handler))
        self.assertEqual(result.message, "registry.example.com answered HTTP 503")


class NormalizeUrlTests(SimpleTestCase):
    """Registry URLs are stored as ``host[:port]``."""

    def test_normalize(self) -> None:
        """Scheme, path and case are dropped."""
        self.assertEqual(client.normalize_url(" HTTPS://GHCR.io/v2/ "), "ghcr.io")
        self.assertEqual(client.normalize_url("registry:5000"), "registry:5000")

    def test_valid(self) -> None:
        """Host names and ports only."""
        self.assertTrue(client.is_valid_url("registry-1.docker.io"))
        self.assertTrue(client.is_valid_url("10.0.0.5:5000"))
        self.assertFalse(client.is_valid_url("bad host"))
        self.assertFalse(client.is_valid_url(""))


class CheckRegistryTests(TestCase):
    """``check_registry`` tests a saved registry and records the result."""

    def test_records_result(self) -> None:
        """The stored secret is used and the result saved."""
        registry = make_registry(auth=Registry.Auth.TOKEN, username="pull", secret="s3cret")
        with mock.patch.object(client, "TRANSPORT", fake_registry()):
            result = client.check_registry(registry)
        self.assertTrue(result.ok)
        registry.refresh_from_db()
        self.assertTrue(registry.last_test_ok)
        self.assertEqual(registry.last_test_message, result.message)
