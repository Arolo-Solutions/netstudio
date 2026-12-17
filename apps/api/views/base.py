"""Base of the public API views: token authentication, JSON in and out, errors.

- Authentication: ``Authorization: Bearer nst_...`` only. The session cookie of the UI is never
  read: ``request.user`` is replaced by the user of the token, and the views are exempt from
  CSRF because no cookie authenticates them (no CSRF exposure).
- Scope: a ``read`` token gets 403 ``read_only_token`` on every method but GET and HEAD; the
  actions check the scope again (``Caller.require_write``).
- Rate limits (``apps.daemonapi.services.ratelimit``): 401 answers per client address, then
  calls per token; 429 ``rate_limited`` with ``Retry-After`` over a limit.
- Errors: ``{"error": {"code", "message", "details"}}``; an unexpected exception is logged and
  answered 500 with the request id, never with its traceback.
- While the view runs, the token name is the API context (``apps.core.apicontext``): every
  operation it starts says "via API token <name>" in the activity.
"""

import json
import logging
from typing import Any

from django.core.exceptions import PermissionDenied, RequestDataTooBig
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.api.services.access import READ_SCOPE, Caller
from apps.api.services.errors import ApiError, BadRequest, TooLarge
from apps.api.services.tokens import authenticate
from apps.core.apicontext import acting_with_token
from apps.daemonapi.services import ratelimit

logger = logging.getLogger(__name__)

#: Methods a ``read`` token may use.
READ_METHODS = ("GET", "HEAD", "OPTIONS")
#: Default and largest page size of a list (``?page_size``), and the largest page number.
PAGE_SIZE, MAX_PAGE_SIZE, MAX_PAGE = 50, 200, 10**6
#: One megabyte.
MB = 1024 * 1024
#: Body caps of the endpoints that take large JSON (``ApiView.body_limit``): the import holds a
#: zip of 50 MB at most in base64 (4/3 of it), a configuration upload 10 MB of text (JSON
#: escaping can double it). Other endpoints keep Django's ``DATA_UPLOAD_MAX_MEMORY_SIZE``.
IMPORT_BODY_LIMIT = 70 * MB
CONFIG_BODY_LIMIT = 21 * MB
#: Realm of the ``WWW-Authenticate`` header of a 401.
REALM = 'Bearer realm="netstudio"'


def error_response(status: int, code: str, message: str, details: Any = None) -> JsonResponse:
    """Return the error answer of the API."""
    body = {"error": {"code": code, "message": message, "details": details}}
    response = JsonResponse(body, status=status)
    if status == 401:
        response["WWW-Authenticate"] = REALM
    return response


def too_many(retry_after: int) -> JsonResponse:
    """Return the 429 answer of a rate limit, with ``Retry-After``."""
    response = error_response(429, "rate_limited", "Too many requests, try again later.")
    response["Retry-After"] = str(retry_after)
    return response


def authenticate_request(request: HttpRequest):
    """Return ``(caller, None)`` for a valid token, else ``(None, the 401 or 429 answer)``.

    Shared by the REST views and the MCP endpoint.
    """
    address = ratelimit.client_address(request)
    wait = ratelimit.blocked(ratelimit.API_AUTH_FAILURES, address)
    if wait:
        return None, too_many(wait)
    token = authenticate(request.headers.get("Authorization", ""), address)
    if token is None:
        ratelimit.hit(ratelimit.API_AUTH_FAILURES, address)
        return None, error_response(
            401,
            "unauthorized",
            "Missing, unknown, expired or revoked API token: send Authorization: Bearer nst_...",
        )
    wait = ratelimit.hit(ratelimit.API_TOKEN, str(token.pk)) or ratelimit.hit(
        ratelimit.API_USER, str(token.user_id)
    )
    if wait:
        return None, too_many(wait)
    # The token acts as its user; the session of the browser, if any, is ignored.
    request.user = token.user
    return Caller(user=token.user, token=token), None


@method_decorator(csrf_exempt, name="dispatch")
class ApiView(View):
    """A public API endpoint. Subclasses read ``self.caller`` and ``self.json()``."""

    caller: Caller
    #: Largest body of the endpoint in bytes; None: Django's ``DATA_UPLOAD_MAX_MEMORY_SIZE``.
    body_limit: int | None = None

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """Authenticate, check the scope, run the handler and map the errors."""
        caller, refused = authenticate_request(request)
        if refused is not None:
            return refused
        self.caller = caller
        if request.method == "HEAD" and "get" in self.http_method_names:
            # HEAD is a read method: it answers as GET (``View.setup`` binds ``head``).
            self.http_method_names = [*self.http_method_names, "head"]
        if request.method not in READ_METHODS and not caller.token.can_write:
            return error_response(403, "read_only_token", READ_SCOPE)
        with acting_with_token(caller.token.name):
            try:
                return super().dispatch(request, *args, **kwargs)
            except ApiError as error:
                return error_response(error.status, error.code, error.message, error.details)
            except Http404:
                return error_response(404, "not_found", "Not found.")
            except PermissionDenied as error:
                return error_response(403, "forbidden", str(error) or "Not allowed.")
            except RequestDataTooBig:
                return error_response(413, "too_large", "The body is too large.")
            except Exception:
                logger.exception("API %s %s failed", request.method, request.path)
                reference = getattr(request, "request_id", "")
                return error_response(
                    500, "server_error", f"Internal error, see the NetStudio log ({reference})."
                )

    def http_method_not_allowed(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Answer a method the endpoint does not take with the JSON error (405)."""
        response = error_response(405, "method_not_allowed", f"{request.method} is not allowed.")
        response["Allow"] = ", ".join(m.upper() for m in self._allowed_methods())
        return response

    def json(self, *, required: bool = True) -> dict:
        """Return the JSON object of the body (400 when it is not one, 413 over the cap)."""
        raw = read_body(self.request, self.body_limit)
        if not raw:
            if required:
                raise BadRequest("Send a JSON object as the body.")
            return {}
        try:
            data = json.loads(raw)
        except UnicodeDecodeError, json.JSONDecodeError:
            raise BadRequest("The body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise BadRequest("The body must be a JSON object.")
        return data


def read_body(request: HttpRequest, limit: int | None) -> bytes:
    """Return the body of ``request``, read up to ``limit`` bytes (``TooLarge`` over it).

    ``limit`` None keeps Django's ``DATA_UPLOAD_MAX_MEMORY_SIZE`` (``request.body``); a set cap
    reads the stream itself, like the daemon API (``DaemonView.read_body``).
    """
    if limit is None:
        try:
            return request.body
        except RequestDataTooBig:
            raise TooLarge("The body is too large (2.5 MB at most here).") from None
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        raise BadRequest("Bad Content-Length.") from None
    too_large = TooLarge(f"The body is too large ({limit // MB} MB at most here).")
    if length > limit:
        raise too_large
    body = request.read(limit + 1)
    if len(body) > limit:
        raise too_large
    return body


def ok(data: Any, status: int = 200) -> JsonResponse:
    """Return ``data`` as JSON."""
    return JsonResponse(data, status=status, safe=False)


def clamp_page(page: int, size: int, count: int) -> int:
    """Return ``page`` between 1 and the last page of ``count`` rows (``MAX_PAGE`` at most)."""
    last = max(1, -(-count // size))
    return max(1, min(page, last, MAX_PAGE))


def paginate(request: HttpRequest, items, serialize) -> dict:
    """Return one page of ``items`` (a queryset or a list): ``?page`` from 1 (past the last
    page: the last one), ``?page_size`` up to ``MAX_PAGE_SIZE``."""
    try:
        page = int(request.GET.get("page") or 1)
        size = int(request.GET.get("page_size") or PAGE_SIZE)
    except ValueError:
        raise BadRequest("page and page_size must be integers.") from None
    return page_of(items, page, size, serialize)


def page_of(items, page: int, size: int, serialize) -> dict:
    """Return page ``page`` of ``size`` rows of ``items``, the answer of every list of the API
    and of the MCP list tools: ``count``, ``page``, ``page_size``, ``pages``, ``results``.

    A page past the last one is the last one, a page below 1 the first one; ``size`` outside
    1 to ``MAX_PAGE_SIZE`` is a ``BadRequest``.
    """
    if not 1 <= size <= MAX_PAGE_SIZE:
        raise BadRequest(f"page_size must be between 1 and {MAX_PAGE_SIZE}.")
    count = items.count() if hasattr(items, "count") and not isinstance(items, list) else len(items)
    page = clamp_page(page, size, count)
    start = (page - 1) * size
    rows = list(items[start : start + size])
    return {
        "count": count,
        "page": page,
        "page_size": size,
        "pages": max(1, -(-count // size)),
        "results": [serialize(row) for row in rows],
    }
