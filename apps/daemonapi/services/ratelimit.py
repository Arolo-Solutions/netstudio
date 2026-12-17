"""Rate limits of the daemon API.

Fixed one-minute windows counted in the Django cache (Redis in production, so the gunicorn
workers share them). Three limits, from the settings:

- ``DAEMON_RATE_LIMIT_PER_HOST``: calls of one enrolled daemon (a runaway daemon loop), but the
  terminal relay, counted on its own in ``DAEMON_RATE_LIMIT_TERMINAL``;
- ``DAEMON_RATE_LIMIT_ENROLL``: enrollment attempts per client address (token guessing);
- ``DAEMON_RATE_LIMIT_AUTH_FAILURES``: calls refused with 401 per client address and presented
  host id (credential guessing), so hosts behind one NAT do not share it; calls that present no
  host id count per client address (``auth_failure_ident``). Once over it, a refused call gets
  429 instead of 401. The credential is checked first: a valid one always goes through, so
  nobody locks a daemon out by sending bad credentials in its name.

The public API and the MCP endpoint (``apps.api``) count
with the same windows: ``API_RATE_LIMIT_PER_TOKEN`` calls of one personal API token,
``API_RATE_LIMIT_PER_USER`` calls of all the tokens of one user, and
``API_RATE_LIMIT_AUTH_FAILURES`` calls refused with 401 per client address.

The web terminal calls of a browser user count in ``TERMINAL_RATE_LIMIT_PER_USER``.

A limit of 0 is off. A cache that does not answer never blocks the daemons: the call goes
through and a warning is logged.
"""

import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest

logger = logging.getLogger(__name__)

#: Length of a counting window, in seconds.
WINDOW = 60

HOST = "host"
#: The terminal relay of one host, counted apart from its other calls.
TERMINAL_HOST = "terminal-host"
#: The terminal calls of one browser user.
TERMINAL_USER = "terminal-user"
ENROLL = "enroll"
AUTH_FAILURES = "auth-failures"
API_TOKEN = "api-token"
API_USER = "api-user"
API_AUTH_FAILURES = "api-auth-failures"
#: Scopes that ``blocked`` refuses once the count reaches the limit (counted after the fact).
BLOCKED_AT_LIMIT = {AUTH_FAILURES, API_AUTH_FAILURES}
#: Scopes whose refused calls are not counted: a terminal relay or a page that retries during a
#: refusal must not keep itself refused until the end of the window.
REFUSED_NOT_COUNTED = {TERMINAL_HOST, TERMINAL_USER}


def limit_of(scope: str) -> int:
    """Return the per-minute limit of ``scope`` from the settings (0: no limit)."""
    return {
        HOST: settings.DAEMON_RATE_LIMIT_PER_HOST,
        TERMINAL_HOST: settings.DAEMON_RATE_LIMIT_TERMINAL,
        TERMINAL_USER: settings.TERMINAL_RATE_LIMIT_PER_USER,
        ENROLL: settings.DAEMON_RATE_LIMIT_ENROLL,
        AUTH_FAILURES: settings.DAEMON_RATE_LIMIT_AUTH_FAILURES,
        API_TOKEN: settings.API_RATE_LIMIT_PER_TOKEN,
        API_USER: settings.API_RATE_LIMIT_PER_USER,
        API_AUTH_FAILURES: settings.API_RATE_LIMIT_AUTH_FAILURES,
    }[scope]


def client_address(request: HttpRequest) -> str:
    """Return the address of the client of ``request``.

    Behind Caddy (``TRUST_X_FORWARDED_FOR``) it is the last ``X-Forwarded-For`` entry, the one
    Caddy writes: entries before it come from the client and can be forged.
    """
    if settings.TRUST_X_FORWARDED_FOR:
        last = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        if last:
            return last
    return request.META.get("REMOTE_ADDR") or "unknown"


def auth_failure_ident(request: HttpRequest) -> str:
    """Return what the refused-call limit counts for ``request``.

    ``address:<client address>/host:<host id>`` for a ``Bearer <host-id>.<secret>`` header, the
    id as the credential check reads it (leading zeros dropped, so ``007`` and ``7`` share one
    count); ``address:<client address>`` when the header presents no valid host id
    (``parse_bearer``: a 5000-digit id included).
    """
    # Here: the credentials module loads the report services, this one only the cache.
    from apps.daemonapi.services.credentials import parse_bearer

    address = f"address:{client_address(request)}"
    parsed = parse_bearer(request.headers.get("Authorization", ""))
    if parsed is not None:
        return f"{address}/host:{parsed[0]}"
    return address


def _key(scope: str, ident: str, now: float) -> str:
    """Return the cache key of the window of ``now`` for ``scope`` and ``ident``."""
    return f"daemon-rate:{scope}:{ident}:{int(now // WINDOW)}"


def _retry_after(now: float) -> int:
    """Return the seconds left until the next window (at least 1)."""
    return max(1, WINDOW - int(now % WINDOW))


def hit(scope: str, ident: str, now: float | None = None) -> int | None:
    """Count one call of ``ident`` in ``scope``.

    Return the seconds to wait (``Retry-After``) when the call is over the limit, else None.
    """
    limit = limit_of(scope)
    if limit <= 0:
        return None
    now = time.time() if now is None else now
    key = _key(scope, ident, now)
    try:
        cache.add(key, 0, timeout=WINDOW * 2)
        count = cache.incr(key)
    except Exception:
        logger.warning("Daemon API rate limit %s not counted: the cache did not answer", scope)
        return None
    # The call that reaches the limit is logged once. Auth failures are counted after the
    # refusal and ``blocked`` stops the address at the limit itself: count limit+1 never comes.
    if count == (limit if scope in BLOCKED_AT_LIMIT else limit + 1):
        logger.warning("Daemon API rate limit %s reached by %s (%s/min)", scope, ident, limit)
    if count <= limit:
        return None
    if scope in REFUSED_NOT_COUNTED:
        try:
            cache.decr(key)
        except Exception:
            logger.warning(
                "Daemon API rate limit %s not given back: the cache did not answer", scope
            )
    return _retry_after(now)


def blocked(scope: str, ident: str, now: float | None = None) -> int | None:
    """Return the seconds to wait when ``ident`` is already over the limit of ``scope``.

    Unlike ``hit``, the call is not counted.
    """
    limit = limit_of(scope)
    if limit <= 0:
        return None
    now = time.time() if now is None else now
    try:
        count = cache.get(_key(scope, ident, now), 0)
    except Exception:
        logger.warning("Daemon API rate limit %s not read: the cache did not answer", scope)
        return None
    return _retry_after(now) if count >= limit else None
