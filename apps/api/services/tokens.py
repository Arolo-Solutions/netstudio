"""Personal API tokens.

A token is ``nst_`` followed by 43 random URL-safe characters (256 bits). Only its SHA-256 is
stored, in a unique column: ``authenticate`` looks the hash up, then compares it again in
constant time. A token authenticates while it is not revoked, not expired and its user is
active and still holds a role. ``last_used_at`` and ``last_used_ip`` are written at most once a
minute, so a busy agent does not write a row on every call.
"""

import hmac
import ipaddress
import logging
import secrets
from datetime import timedelta

from django.db.models import QuerySet
from django.utils import timezone

from apps.api.models import ApiToken
from apps.core import events
from apps.hosts.services import hash_secret
from apps.labs.services.access import is_administrator, role_of

logger = logging.getLogger(__name__)

#: Prefix of every API token, so that one is recognised in a pasted command or a log.
TOKEN_PREFIX = "nst_"
#: Characters of the token kept in clear (``prefix``), prefix included.
SHOWN_CHARS = 10
#: Expiry choices of the token page, in days; None (never) is for administrators only.
EXPIRY_DAYS = (30, 90, 365)
#: Active tokens one user may hold at once.
MAX_ACTIVE_TOKENS = 50
#: ``last_used_at`` of a token is written at most this often.
LAST_USED_EVERY = timedelta(minutes=1)


class TokenRefused(ValueError):
    """A token NetStudio does not create, with the reason for the user."""


def active_tokens(user) -> QuerySet[ApiToken]:
    """Return the tokens of ``user`` that are neither revoked nor expired."""
    now = timezone.now()
    return ApiToken.objects.filter(user=user, revoked_at__isnull=True).exclude(expires_at__lte=now)


def create_token(user, name: str, scope: str, days: int | None) -> tuple[ApiToken, str]:
    """Create a token of ``user``; return the row and the token in clear, to show once.

    ``days`` is one of ``EXPIRY_DAYS``, or None for a token that never expires, which only an
    administrator may create. Raises ``TokenRefused``.
    """
    name = name.strip()
    if not name:
        raise TokenRefused("Give the token a name.")
    if scope not in ApiToken.Scope.values:
        raise TokenRefused("Pick read only or read and write.")
    if days is None and not is_administrator(user):
        raise TokenRefused("Only administrators create tokens that never expire.")
    if days is not None and days not in EXPIRY_DAYS:
        raise TokenRefused("Pick 30, 90 or 365 days.")
    if role_of(user) is None:
        raise TokenRefused("Your account has no role yet: ask an administrator.")
    if active_tokens(user).count() >= MAX_ACTIVE_TOKENS:
        raise TokenRefused(f"You already have {MAX_ACTIVE_TOKENS} tokens: revoke one first.")
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = timezone.now()
    token = ApiToken.objects.create(
        user=user,
        name=name[:100],
        prefix=secret[:SHOWN_CHARS],
        token_hash=hash_secret(secret),
        scope=scope,
        expires_at=now + timedelta(days=days) if days is not None else None,
    )
    changes = [("Scope", "", token.get_scope_display())]
    changes.append(("Expires", "", f"{token.expires_at:%Y-%m-%d}" if days else "never"))
    events.record("token.created", f"Token {token.name}", user=user, changes=changes)
    logger.info("API token %s (%s, %s) created for user %s", token.pk, name, scope, user.pk)
    return token, secret


def parse_bearer(authorization: str) -> str | None:
    """Return the token of a ``Bearer nst_...`` header, or None."""
    scheme, _, value = authorization.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value.startswith(TOKEN_PREFIX):
        return None
    # A token is 47 characters; anything much longer is not one (and is not hashed).
    if len(value) > 128:
        return None
    return value


def authenticate(authorization: str, address: str = "") -> ApiToken | None:
    """Return the active token of an ``Authorization`` header, or None (answered with 401).

    The user must be active and hold a role (a user whose role was taken away loses the API
    too, as they lose the UI); a token that never expires also needs its user to still be an
    administrator.
    """
    value = parse_bearer(authorization)
    if value is None:
        return None
    address = _ip(address)
    digest = hash_secret(value)
    token = ApiToken.objects.select_related("user").filter(token_hash=digest).first()
    if token is None or not hmac.compare_digest(token.token_hash, digest):
        return None
    now = timezone.now()
    if not token.is_active(now) or not token.user.is_active or role_of(token.user) is None:
        return None
    if token.expires_at is None and not is_administrator(token.user):
        # A token that never expires is for administrators: its owner was demoted.
        return None
    changed = token.last_used_ip != (address or None)
    if changed or token.last_used_at is None or now - token.last_used_at >= LAST_USED_EVERY:
        ApiToken.objects.filter(pk=token.pk).update(
            last_used_at=now, last_used_ip=address or None, updated_at=now
        )
        token.last_used_at, token.last_used_ip = now, address or None
    return token


def _ip(address: str) -> str:
    """Return ``address`` when it is an IP address (``last_used_ip``), else ``""``."""
    try:
        return str(ipaddress.ip_address(address))
    except ValueError:
        return ""


def visible_tokens(user) -> QuerySet[ApiToken]:
    """Return the tokens ``user`` manages: their own; every token for an administrator."""
    tokens = ApiToken.objects.select_related("user", "revoked_by")
    if is_administrator(user):
        return tokens
    return tokens.filter(user=user)


def revoke_token(token: ApiToken, by) -> bool:
    """Revoke ``token`` (its user or an administrator); False when it was already revoked."""
    if token.revoked_at is not None:
        return False
    now = timezone.now()
    ApiToken.objects.filter(pk=token.pk).update(revoked_at=now, revoked_by=by, updated_at=now)
    token.revoked_at, token.revoked_by = now, by
    owner = token.user.get_username()
    events.record("token.revoked", f"Token {token.name} of {owner}", user=by)
    logger.info("API token %s of user %s revoked by user %s", token.pk, token.user_id, by.pk)
    return True
