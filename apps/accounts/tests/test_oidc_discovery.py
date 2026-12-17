"""The OIDC endpoints from the discovery document or from variables (``config.oidc``)."""

import json

import httpx
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from config.oidc import provider_endpoints

URL = "https://sso.example.test/.well-known/openid-configuration"
DOCUMENT = {
    "authorization_endpoint": "https://sso.example.test/oauth/v2/authorize",
    "token_endpoint": "https://sso.example.test/oauth/v2/token",
    "userinfo_endpoint": "https://sso.example.test/oidc/v1/userinfo",
    "jwks_uri": "https://sso.example.test/oauth/v2/keys",
}
VARIABLES = {
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "https://env.example.test/authorize",
    "OIDC_OP_TOKEN_ENDPOINT": "https://env.example.test/token",
    "OIDC_OP_USER_ENDPOINT": "https://env.example.test/userinfo",
    "OIDC_OP_JWKS_ENDPOINT": "https://env.example.test/keys",
}


def client(status: int = 200, body=None, error: Exception | None = None) -> httpx.Client:
    """A client whose provider answers ``body`` (or fails with ``error``)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if error is not None:
            raise error
        return httpx.Response(status, content=body if isinstance(body, bytes) else json.dumps(body))

    return httpx.Client(transport=httpx.MockTransport(handler))


class DiscoveryTests(SimpleTestCase):
    """The document gives the endpoints; the variables are the fallback."""

    def test_the_document_gives_the_four_endpoints(self) -> None:
        """Each variable takes the endpoint of the document."""
        endpoints = provider_endpoints(
            {"OIDC_OP_DISCOVERY_ENDPOINT": URL}, client=client(body=DOCUMENT)
        )
        self.assertEqual(endpoints["OIDC_OP_USER_ENDPOINT"], DOCUMENT["userinfo_endpoint"])
        self.assertEqual(endpoints["OIDC_OP_JWKS_ENDPOINT"], DOCUMENT["jwks_uri"])
        self.assertEqual(len(endpoints), 4)

    def test_discovery_wins_over_the_variables(self) -> None:
        """As in the other Arolo applications."""
        environ = {"OIDC_OP_DISCOVERY_ENDPOINT": URL, **VARIABLES}
        endpoints = provider_endpoints(environ, client=client(body=DOCUMENT))
        self.assertEqual(endpoints["OIDC_OP_TOKEN_ENDPOINT"], DOCUMENT["token_endpoint"])

    def test_a_failed_discovery_falls_back_to_the_variables(self) -> None:
        """Network error, HTTP error and bad JSON each log a warning and use the variables."""
        environ = {"OIDC_OP_DISCOVERY_ENDPOINT": URL, **VARIABLES}
        failures = (
            client(error=httpx.ConnectError("down")),
            client(status=503, body={}),
            client(body=b"not json"),
        )
        for failing in failures:
            with self.subTest(), self.assertLogs("config.oidc", "WARNING") as logs:
                endpoints = provider_endpoints(environ, client=failing)
            self.assertEqual(
                endpoints["OIDC_OP_TOKEN_ENDPOINT"], VARIABLES["OIDC_OP_TOKEN_ENDPOINT"]
            )
            self.assertIn("Falling back", logs.output[0])

    def test_without_discovery_the_variables_are_used(self) -> None:
        """No document is read."""
        self.assertEqual(provider_endpoints(VARIABLES), VARIABLES)

    def test_a_missing_endpoint_stops_the_start(self) -> None:
        """A failed discovery and no variables: the message names what is missing."""
        with (
            self.assertLogs("config.oidc", "WARNING"),
            self.assertRaisesMessage(ImproperlyConfigured, "OIDC_OP_JWKS_ENDPOINT"),
        ):
            provider_endpoints(
                {"OIDC_OP_DISCOVERY_ENDPOINT": URL}, client=client(error=httpx.ConnectError("x"))
            )
        partial = {**DOCUMENT}
        del partial["jwks_uri"]
        with self.assertRaisesMessage(ImproperlyConfigured, "OIDC_OP_JWKS_ENDPOINT is not set"):
            provider_endpoints({"OIDC_OP_DISCOVERY_ENDPOINT": URL}, client=client(body=partial))

    def test_the_url_must_be_https_outside_debug(self) -> None:
        """``http://`` is refused, and allowed in DEBUG."""
        http_url = URL.replace("https", "http")
        with self.assertRaisesMessage(ImproperlyConfigured, "https://"):
            provider_endpoints(
                {"OIDC_OP_DISCOVERY_ENDPOINT": http_url}, client=client(body=DOCUMENT)
            )
        endpoints = provider_endpoints(
            {"OIDC_OP_DISCOVERY_ENDPOINT": http_url}, allow_http=True, client=client(body=DOCUMENT)
        )
        self.assertEqual(endpoints["OIDC_OP_TOKEN_ENDPOINT"], DOCUMENT["token_endpoint"])
