"""How the pages name the SSO: ``OIDC_PROVIDER_NAME`` when set, else a plain "SSO".

The button reads "Sign in with SSO" or "Sign in with <name>"; the texts say "the SSO" or the
name.
"""

from django.conf import settings
from django.http import HttpRequest

from apps.core.edition import call


def sso_name() -> str:
    """Return the name of the provider for a button: ``OIDC_PROVIDER_NAME``, else "SSO"."""
    return settings.OIDC_PROVIDER_NAME or "SSO"


def external_source() -> str:
    """Return what the texts call the sign-in an edition brings, empty while it is off."""
    return call(settings.EDITION.sign_in_source, default="")


def sso_source() -> str:
    """Return where the accounts come from as a text names it: ``OIDC_PROVIDER_NAME``, the source
    of an edition, both, else "the SSO"."""
    names = (settings.OIDC_PROVIDER_NAME, external_source())
    return " or ".join(name for name in names if name) or "the SSO"


def sign_in_role() -> str:
    """Return how the people of the SSO get their role, for the Users tab."""
    default = "An account is created at the first sign-in, with the Lab user role. Change it here."
    return call(settings.EDITION.sign_in_role) or default


def sso_enabled() -> bool:
    """Return True when accounts can come from outside: OpenID Connect or an edition."""
    return settings.OIDC_ENABLED or bool(external_source())


def sso_words(request: HttpRequest) -> dict:
    """Context processor: ``sso_name`` and ``sso_source`` for every template, which calls them
    where it shows them."""
    return {"sso_name": sso_name, "sso_source": sso_source}
