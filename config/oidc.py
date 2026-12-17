"""The endpoints of the OIDC provider, from its discovery document or from variables.

mozilla-django-oidc wants four endpoints and does not read the discovery document of the
provider. ``provider_endpoints`` gives them, as the other Arolo applications do (arolo-central,
arolo-comm, chiffrosoft, arolo-public-site):

- ``OIDC_OP_DISCOVERY_ENDPOINT`` (``<issuer>/.well-known/openid-configuration``), when set, gives
  the four endpoints;
- if the document cannot be read (network, bad JSON, provider down), a warning is logged and the
  ``OIDC_OP_*_ENDPOINT`` variables are used instead;
- an endpoint still missing stops the start with the reason, instead of a sign-in that fails
  later (the other applications start with an empty one).

The document is read once per process, at start (5 s at most). Outside DEBUG its URL must be
``https://``: a provider reached in clear could be made to name its own endpoints.
"""

import logging
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx
from django.core.exceptions import ImproperlyConfigured

#: The variable of each endpoint, and its name in the discovery document.
ENDPOINTS = {
    "OIDC_OP_AUTHORIZATION_ENDPOINT": "authorization_endpoint",
    "OIDC_OP_TOKEN_ENDPOINT": "token_endpoint",
    "OIDC_OP_USER_ENDPOINT": "userinfo_endpoint",
    "OIDC_OP_JWKS_ENDPOINT": "jwks_uri",
}

logger = logging.getLogger(__name__)

#: Seconds the discovery document may take.
DISCOVERY_TIMEOUT = 5


def check_url(url: str, *, allow_http: bool = False) -> None:
    """Refuse a discovery URL that is not ``https://`` (``http://`` only in DEBUG)."""
    scheme = urlsplit(url).scheme
    if scheme != "https" and not (allow_http and scheme == "http"):
        raise ImproperlyConfigured(
            f"OIDC_OP_DISCOVERY_ENDPOINT must be an https:// URL, not {url!r}."
        )


def read_discovery(url: str, *, client: httpx.Client | None = None) -> dict:
    """Return the discovery document at ``url``; ``ImproperlyConfigured`` says why it cannot."""
    try:
        if client is not None:
            response = client.get(url, timeout=DISCOVERY_TIMEOUT)
        else:
            response = httpx.get(url, timeout=DISCOVERY_TIMEOUT, follow_redirects=True)
        response.raise_for_status()
        document = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise ImproperlyConfigured(f"OIDC discovery failed for {url}: {error}.") from error
    if not isinstance(document, dict):
        raise ImproperlyConfigured(f"OIDC discovery at {url} is not a JSON object.")
    return document


def provider_endpoints(
    environ: Mapping[str, str], *, allow_http: bool = False, client: httpx.Client | None = None
) -> dict[str, str]:
    """Return ``{OIDC_OP_*: URL}`` for the four endpoints (see the module)."""
    explicit = {name: (environ.get(name) or "").strip() for name in ENDPOINTS}
    url = (environ.get("OIDC_OP_DISCOVERY_ENDPOINT") or "").strip()
    document: dict = {}
    if url:
        check_url(url, allow_http=allow_http)
        try:
            document = read_discovery(url, client=client)
        except ImproperlyConfigured as error:
            logger.warning("%s Falling back to the OIDC_OP_*_ENDPOINT variables.", error)
    endpoints = {
        name: str(document.get(key) or "") or explicit[name] for name, key in ENDPOINTS.items()
    }
    missing = [name for name, value in endpoints.items() if not value]
    if missing:
        raise ImproperlyConfigured(
            "OIDC is on (OIDC_RP_CLIENT_ID is set) but "
            + ", ".join(missing)
            + (" is" if len(missing) == 1 else " are")
            + " not set: give OIDC_OP_DISCOVERY_ENDPOINT (reachable) or the four endpoints."
        )
    return endpoints
