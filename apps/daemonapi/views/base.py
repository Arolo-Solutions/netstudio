"""Base of the daemon API views: JSON in and out, daemon authentication, version headers.

Every response carries the server version and ``DAEMON_MIN_VERSION``. Errors are
``{"code": ..., "message": ...}`` with 400 (bad body), 401 (no or revoked credential),
404 (unknown job), 409 (job in the wrong state), 429 (rate limit, with ``Retry-After``:
``apps.daemonapi.services.ratelimit``) or 500 (an unexpected error, logged with its traceback).
"""

import json
import logging
import tomllib
from functools import cache
from typing import Any

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.daemonapi.payloads import BadPayload
from apps.daemonapi.services import authenticate, ratelimit
from apps.hosts.models import Host
from apps.operations.services import JobConflict, JobNotFound

logger = logging.getLogger(__name__)

VERSION_HEADER = "X-NetStudio-Version"
MIN_DAEMON_HEADER = "X-NetStudio-Min-Daemon-Version"
#: The same header under its name before the rename (2026-11-03), read by daemons not upgraded.
MIN_DAEMON_HEADER_OLD = "X-NetStudio-Min-Agent-Version"


@cache
def server_version() -> str:
    """Return the NetStudio version, from ``pyproject.toml``."""
    with (settings.BASE_DIR / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)["project"]["version"]


def error(status: int, code: str, message: str) -> JsonResponse:
    """Return an error response the daemon can log as is."""
    return JsonResponse({"code": code, "message": message}, status=status)


def too_many(retry_after: int) -> JsonResponse:
    """Return the 429 answer of a rate limit; the daemon retries it with backoff."""
    response = error(429, "rate_limited", "Too many requests, try again later.")
    response["Retry-After"] = str(retry_after)
    return response


@method_decorator(csrf_exempt, name="dispatch")
class DaemonView(View):
    """A daemon API endpoint. The daemon is authenticated unless ``public`` is True.

    Subclasses read ``self.host`` (the host of the daemon) and ``self.read_json()``.
    """

    public = False
    host: Host | None = None
    #: Rate limit scope of the calls of an enrolled daemon (``ratelimit.HOST``, the terminal
    #: relay has its own).
    rate_scope = ratelimit.HOST
    #: Name of the setting that caps the body of this endpoint, in bytes. None: Django's
    #: ``DATA_UPLOAD_MAX_MEMORY_SIZE`` (``request.body``). A set cap reads the stream itself,
    #: like the image upload chunks, so the browser endpoints keep the default.
    body_limit_setting: str | None = None

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Authenticate, run the handler, map errors and add the version headers."""
        try:
            response = self._run(request, *args, **kwargs)
        except BadPayload as exc:
            response = error(400, "bad_request", str(exc))
        except JobNotFound:
            response = error(404, "job_not_found", "No such job for this host.")
        except JobConflict as exc:
            response = error(409, "job_conflict", str(exc))
        except Exception:
            # Still JSON with the version headers, so the daemon logs it and retries.
            logger.exception("Daemon API %s %s failed", request.method, request.path)
            reference = getattr(request, "request_id", "")
            response = error(
                500,
                "server_error",
                f"Internal error, see the NetStudio log (request {reference}).",
            )
        response[VERSION_HEADER] = server_version()
        response[MIN_DAEMON_HEADER] = settings.DAEMON_MIN_VERSION
        response[MIN_DAEMON_HEADER_OLD] = settings.DAEMON_MIN_VERSION
        return response

    def _run(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Apply the rate limits, authenticate the daemon (unless public), then dispatch."""
        if self.public:
            wait = ratelimit.hit(ratelimit.ENROLL, ratelimit.client_address(request))
            if wait:
                return too_many(wait)
            return super().dispatch(request, *args, **kwargs)
        # The credential first: the failures of other clients that name this host must never
        # lock its daemon out. Only refused calls meet the failure limit.
        self.host = authenticate(request.headers.get("Authorization", ""))
        if self.host is None:
            presented = ratelimit.auth_failure_ident(request)
            wait = ratelimit.blocked(ratelimit.AUTH_FAILURES, presented)
            if wait:
                return too_many(wait)
            ratelimit.hit(ratelimit.AUTH_FAILURES, presented)
            return error(401, "unauthorized", "Unknown or revoked daemon credential.")
        wait = ratelimit.hit(self.rate_scope, str(self.host.pk))
        if wait:
            return too_many(wait)
        return super().dispatch(request, *args, **kwargs)

    def read_body(self) -> bytes:
        """Return the request body, refused over the cap of the endpoint (``BadPayload``)."""
        if self.body_limit_setting is None:
            try:
                return self.request.body
            except RequestDataTooBig:
                raise BadPayload("The body is too large.") from None
        limit = getattr(settings, self.body_limit_setting)
        try:
            length = int(self.request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise BadPayload("Bad Content-Length.") from None
        if length > limit:
            raise BadPayload("The body is too large.")
        body = self.request.read(limit + 1)
        if len(body) > limit:
            raise BadPayload("The body is too large.")
        return body

    def read_json(self) -> dict[str, Any]:
        """Return the JSON object of the request body, or raise ``BadPayload``."""
        try:
            data = json.loads(self.read_body() or b"{}")
        except ValueError, UnicodeDecodeError:
            raise BadPayload("The body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise BadPayload("The body must be a JSON object.")
        return data
