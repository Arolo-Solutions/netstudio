"""``/mcp``: the MCP endpoint, Streamable HTTP, stateless, JSON answers.

- ``POST``: one JSON-RPC message (a batch, a JSON array, is refused: removed from MCP in
  2025-06-18). A request gets ``application/json``; a notification or a response gets 202.
- ``GET`` (the server-to-client SSE stream) and ``DELETE`` (end of a session): 405, the
  server keeps no session and sends nothing on its own.
- Authentication as the API: ``Authorization: Bearer nst_...``; 401 with
  ``WWW-Authenticate: Bearer``. Rate limits and the "via API token" activity as the API.
- ``Origin``: a browser request from another site is refused (403, DNS rebinding);
  ``MCP-Protocol-Version``: an unknown version is refused (400).
"""

import json
import logging
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.http.request import split_domain_port, validate_host
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.api.mcp.server import (
    INVALID_REQUEST,
    PARSE_ERROR,
    SUPPORTED_VERSIONS,
    error_message,
    handle,
)
from apps.api.services.errors import ApiError
from apps.api.views.base import MB, authenticate_request, error_response, read_body
from apps.core.apicontext import acting_with_token

logger = logging.getLogger(__name__)

#: Largest MCP message: an ``import_lab`` zip of about 10 MB in base64, or a configuration of
#: ``node_config`` upload of 10 MB.
MCP_BODY_LIMIT = 16 * MB


def _origin_allowed(request: HttpRequest) -> bool:
    """True without ``Origin`` (agents), or when its host is one NetStudio serves: in
    ``ALLOWED_HOSTS``, or the ``Host`` of the request when ``ALLOWED_HOSTS`` holds ``*``."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    host = urlsplit(origin).netloc
    domain, _ = split_domain_port(host)
    if not domain:
        return False
    if "*" in settings.ALLOWED_HOSTS:
        # Every host is allowed: the Origin must then be the host the request was sent to.
        return host.lower() == request.get_host().lower()
    return validate_host(domain, settings.ALLOWED_HOSTS)


def _rpc(body: dict, status: int = 200) -> JsonResponse:
    """Return a JSON-RPC answer."""
    return JsonResponse(body, status=status)


@method_decorator(csrf_exempt, name="dispatch")
class McpView(View):
    """The MCP endpoint."""

    http_method_names = ["post", "get", "delete"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """No server-to-client stream: 405."""
        return self._not_allowed()

    def delete(self, request: HttpRequest) -> HttpResponse:
        """No session to end: 405."""
        return self._not_allowed()

    def _not_allowed(self) -> HttpResponse:
        """Return 405 with ``Allow: POST``."""
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response

    def post(self, request: HttpRequest) -> HttpResponse:
        """Authenticate, read the message, answer it."""
        if not _origin_allowed(request):
            return error_response(403, "forbidden_origin", "Origin not allowed.")
        caller, refused = authenticate_request(request)
        if refused is not None:
            return refused
        version = request.headers.get("MCP-Protocol-Version")
        if version and version not in SUPPORTED_VERSIONS:
            message = f"Unsupported MCP-Protocol-Version {version}."
            return _rpc(error_message(None, INVALID_REQUEST, message), 400)
        try:
            raw = read_body(request, MCP_BODY_LIMIT)
        except ApiError as error:
            return _rpc(error_message(None, INVALID_REQUEST, error.message), error.status)
        try:
            message = json.loads(raw)
        except UnicodeDecodeError, json.JSONDecodeError:
            return _rpc(error_message(None, PARSE_ERROR, "Parse error: the body is not JSON."), 400)
        if isinstance(message, list):
            text = "Batches are not supported: send one JSON-RPC message per request."
            return _rpc(error_message(None, INVALID_REQUEST, text), 400)
        with acting_with_token(caller.token.name):
            answer = handle(caller, message, getattr(request, "request_id", ""))
        if answer is None:
            return HttpResponse(status=202)
        return _rpc(answer)
