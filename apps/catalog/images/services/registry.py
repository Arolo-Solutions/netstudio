"""Docker Registry HTTP API v2 client, with ``httpx``.

Every call answers the challenge a registry names in ``WWW-Authenticate`` when it answers 401
(``authorized_get``); the connection test is ``GET /v2/`` that way (anonymously, a
Bearer challenge is enough: see ``_anonymous_result``), browsing
(``apps.catalog.images.services.browse``) reads the catalog and the tags the same way:

- ``Bearer realm=...,service=...``: fetch a token from the realm (with the credentials as HTTP
  basic auth, or anonymously), then the same request again with it. Docker Hub, GHCR, GitLab,
  Harbor work this way.
- ``Basic``: the same request again with the credentials.

Registries are always reached over HTTPS. Messages never contain the secret. Tests replace
``TRANSPORT`` with an ``httpx.MockTransport`` (no test reaches the network).
"""

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from apps.catalog.models import Registry

logger = logging.getLogger(__name__)

#: Seconds to wait for the registry (connect and read).
TIMEOUT = 10.0
#: Transport of every client; None is the network. Tests patch it.
TRANSPORT: httpx.BaseTransport | None = None

_URL = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{1,5})?\Z")
_CHALLENGE_PARAM = re.compile(r'(\w+)="([^"]*)"')


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a connection test, as shown to the administrator."""

    ok: bool
    message: str


def normalize_url(value: str) -> str:
    """Return ``value`` as ``host[:port]``: no scheme, no path, lower case."""
    value = value.strip().lower()
    for scheme in ("https://", "http://"):
        value = value.removeprefix(scheme)
    return value.split("/", 1)[0]


def is_valid_url(value: str) -> bool:
    """True when ``value`` (normalised) is a host name or address with an optional port."""
    return bool(_URL.match(value))


def _client() -> httpx.Client:
    """Return an HTTP client for one test."""
    return httpx.Client(timeout=TIMEOUT, transport=TRANSPORT, follow_redirects=True)


def _challenge(response: httpx.Response) -> tuple[str, dict[str, str]]:
    """Parse ``WWW-Authenticate``: return the scheme (lower case) and its parameters."""
    header = response.headers.get("WWW-Authenticate", "")
    scheme, _, params = header.partition(" ")
    return scheme.lower(), dict(_CHALLENGE_PARAM.findall(params))


class InsecureRealmError(httpx.HTTPError):
    """A Bearer challenge names a plain-http token realm while credentials are set."""


def _bearer_token(
    client: httpx.Client, params: dict[str, str], auth: tuple[str, str] | None
) -> str | httpx.Response:
    """Get a token from the realm of a Bearer challenge.

    Return the token, or the realm's answer when it gives none (login refused, rate limit,
    server error) so that ``_result`` explains it.
    """
    realm = params.get("realm")
    if not realm:
        raise httpx.HTTPError("Bearer challenge without realm")
    if auth and urlsplit(realm).scheme.lower() != "https":
        host = urlsplit(realm).hostname or realm
        raise InsecureRealmError(f"The token server {host} is not HTTPS: credentials not sent.")
    query = {key: params[key] for key in ("service", "scope") if params.get(key)}
    response = client.get(realm, params=query, auth=auth)
    if not response.is_success:
        return response
    body = response.json()
    token = body.get("token") or body.get("access_token")
    if not token:
        raise httpx.HTTPError("Token answer without token")
    return token


def new_client() -> httpx.Client:
    """Return an HTTP client for registry calls (browse, connection test)."""
    return _client()


def credentials_of(registry: Registry) -> tuple[str, str] | None:
    """Return ``(user, secret)`` of a saved registry, None when it is anonymous."""
    if registry.auth == Registry.Auth.ANONYMOUS:
        return None
    return registry.username, registry.get_secret()


def authorized_get(
    client: httpx.Client, url: str, credentials: tuple[str, str] | None, **kwargs
) -> httpx.Response:
    """``GET url``, answering a 401 challenge once (see ``authorized_request``)."""
    return authorized_request(client, "GET", url, credentials, **kwargs)


def authorized_request(
    client: httpx.Client,
    method: str,
    url: str,
    credentials: tuple[str, str] | None,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> httpx.Response:
    """``method url``, answering a 401 challenge once (Bearer token, or Basic with credentials).

    Return the last answer; when the token realm refuses, its answer (login refused, rate
    limit), so the caller explains it like any other status.
    """
    headers = dict(headers or {})
    response = client.request(method, url, headers=headers, **kwargs)
    if response.status_code != 401:
        return response
    scheme, params = _challenge(response)
    if scheme == "bearer":
        token = _bearer_token(client, params, credentials)
        if isinstance(token, httpx.Response):
            return token
        headers["Authorization"] = f"Bearer {token}"
        return client.request(method, url, headers=headers, **kwargs)
    if scheme == "basic" and credentials:
        return client.request(method, url, headers=headers, auth=credentials, **kwargs)
    return response


def check_connection(url: str, auth: str, username: str = "", secret: str = "") -> CheckResult:
    """Check that the registry at ``url`` answers and accepts the credentials."""
    credentials = None if auth == Registry.Auth.ANONYMOUS else (username, secret)
    try:
        with _client() as client:
            if credentials is None:
                return _anonymous_result(url, client.get(f"https://{url}/v2/"))
            response = authorized_get(client, f"https://{url}/v2/", credentials)
            return _result(url, response, True)
    except httpx.TimeoutException:
        return CheckResult(False, f"No answer from {url} within {TIMEOUT:g} s")
    except httpx.ConnectError:
        return CheckResult(False, f"Cannot connect to {url}")
    except InsecureRealmError as exc:
        return CheckResult(False, str(exc))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Registry test of %s failed: %s", url, type(exc).__name__)
        return CheckResult(False, f"Unexpected answer from {url}")


def _anonymous_result(url: str, response: httpx.Response) -> CheckResult:
    """Turn the first anonymous ``GET /v2/`` answer into a result.

    A token registry (GHCR, GitLab, Quay, Harbor) answers 401 with a Bearer challenge and
    gives anonymous tokens only for a repository scope: ``/v2/`` itself stays refused although
    public images pull fine. The challenge proves that the registry answers, so it is a success
    for an anonymous registry; a private repository is refused at browse or pull time. Only a
    ``Basic`` challenge (or none) means the whole registry needs credentials.
    """
    if response.status_code == 401 and _challenge(response)[0] == "bearer":
        return CheckResult(True, "Registry answered, anonymous access to public images.")
    return _result(url, response, False)


def _result(url: str, response: httpx.Response, with_credentials: bool) -> CheckResult:
    """Turn the last ``GET /v2/`` answer into a result."""
    status = response.status_code
    if status == 200:
        if with_credentials:
            return CheckResult(True, "Registry answered and accepted the credentials.")
        return CheckResult(True, "Registry answered, anonymous access.")
    if status in (401, 403):
        if with_credentials:
            return CheckResult(False, f"Login refused by {url}")
        return CheckResult(False, f"{url} requires credentials")
    if status == 429:
        return CheckResult(False, f"{url} is limiting requests (HTTP 429), try again later")
    if status == 404:
        return CheckResult(False, f"{url} is not a Docker registry (no /v2/ API)")
    return CheckResult(False, f"{url} answered HTTP {status}")


def check_registry(registry: Registry) -> CheckResult:
    """Test a saved registry with its stored credentials and record the result."""
    result = check_connection(registry.url, registry.auth, registry.username, registry.get_secret())
    registry.record_test(result.ok, result.message)
    logger.info("Registry %s tested: %s", registry.url, "ok" if result.ok else "failed")
    return result
