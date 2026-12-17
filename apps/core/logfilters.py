"""Logging filter that masks secrets in every log line.

``SecretsFilter`` is set on the handlers of ``LOGGING``: it renders the message of a record,
masks the secrets in it (and in its traceback), then lets the record through. Masked:

- ``Authorization`` headers (``Authorization: ...``, ``"Authorization": "..."``,
  ``HTTP_AUTHORIZATION``) and ``Bearer`` credentials;
- ``token=`` query parameters and ``--token <value>`` arguments (the install command);
- enrollment tokens (``nse_...``) and personal API tokens (``nst_...``) wherever they appear;
- URL user info (``https://user:secret@host`` becomes ``https://***@host``);
- skopeo auth files (``--authfile``, ``--src-authfile``, ``netstudio-auth-*``) and the
  temporary Git folders (``ns-git-*``: SSH keys, askpass).

The code that handles a secret still never logs it on purpose: the filter is the safety net.

``ClientErrorFilter`` is set on the ``django.request`` logger: a refused request (403, 404)
stays one WARNING line, without the traceback of the ``PermissionDenied`` or ``Http404`` that
Django attaches to it. Server errors (5xx) keep their traceback.

``RequestIdFilter`` is set on the handlers too: it writes ``request_id`` on every record, the
id of the request (``RequestIdMiddleware``) or Celery task (``config/celery.py``) being served,
``-`` outside of both.
"""

import logging
import re
from contextvars import ContextVar

#: Id of the request or task whose code is running; ``-`` when there is none.
request_id: ContextVar[str] = ContextVar("request_id", default="-")

MASK = "***"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers, as a header line, a dict entry or a WSGI environ key.
    (
        re.compile(
            r"""(?ix)
            (\b(?:http_)?(?:proxy[-_])?authorization\b['"]?\s*[:=]\s*['"]?)
            (?:(?:bearer|basic|token)\s+)?
            [^\s'",}]+
            """
        ),
        rf"\g<1>{MASK}",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"), rf"\g<1> {MASK}"),
    # token= query parameters (also access_token=, private_token=...).
    (re.compile(r"(?i)\b([a-z_]*token=)[^&\s'\"]+"), rf"\g<1>{MASK}"),
    # --token <value> / --token=<value> (daemon install and enroll commands).
    (re.compile(r"(?i)(--token[=\s]+)\S+"), rf"\g<1>{MASK}"),
    # Enrollment tokens (apps.hosts.services.tokens.TOKEN_PREFIX).
    (re.compile(r"\bnse_[A-Za-z0-9_-]+"), f"nse_{MASK}"),
    # Personal API tokens (apps.api.services.tokens.TOKEN_PREFIX).
    (re.compile(r"\bnst_[A-Za-z0-9_-]+"), f"nst_{MASK}"),
    # URL user info.
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s]+@"), rf"\g<1>{MASK}@"),
    # skopeo auth files and the temporary folders that hold secrets.
    (re.compile(r"(--(?:src-|dest-)?authfile[=\s]+)\S+"), rf"\g<1>{MASK}"),
    (re.compile(r"\S*(?:netstudio-auth-|ns-git-)[^\s'\"]*"), MASK),
)


def redact(text: str) -> str:
    """Return ``text`` with the secrets of the module docstring masked."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class SecretsFilter(logging.Filter):
    """Mask secrets in the message, traceback and stack of every record (never drops one)."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Render the message, mask it, and pre-render the masked traceback."""
        try:
            message = record.getMessage()
        except Exception:  # a bad format string must not lose the record
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


class ClientErrorFilter(logging.Filter):
    """Drop the traceback of a 4xx record of ``django.request`` (never drops the record)."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Keep the message; clear ``exc_info`` when the status code is below 500."""
        status = getattr(record, "status_code", None)
        if isinstance(status, int) and status < 500:
            record.exc_info = None
            record.exc_text = None
        return True


class RequestIdFilter(logging.Filter):
    """Set ``record.request_id`` from ``request_id`` (never drops the record)."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Copy the id of the current request or task onto the record."""
        record.request_id = request_id.get()
        return True
