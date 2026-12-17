"""JSON-RPC 2.0 dispatch of the MCP server.

Streamable HTTP transport, stateless, JSON responses: each POST carries one JSON-RPC message
and gets one JSON answer; no session id, no SSE stream (the server runs under WSGI only). Methods:
``initialize``, ``ping``, ``tools/list``, ``tools/call``, ``resources/list``,
``resources/templates/list``, ``resources/read``; notifications are accepted and ignored.
Protocol versions: the handshake-era revisions ``SUPPORTED_VERSIONS``. A client of the
stateless 2026-07-28 envelope probes ``server/discover`` first, gets "method not found" and
falls back to ``initialize``.

Errors: protocol errors are JSON-RPC errors (parse error, invalid request, method not found,
invalid params); a tool that fails (refused, not found, conflict) is a tool result with
``isError`` and the API error in ``structuredContent``. An unexpected exception is logged and
answered with a generic message and the request id, never its traceback.
"""

import json
import logging
import re
from typing import Any

from django.conf import settings

from apps.api.mcp.schema import problems
from apps.api.mcp.tools import BY_NAME, TOOLS
from apps.api.services.access import READ_SCOPE, Caller, lab_for
from apps.api.services.actions import labs as lab_actions
from apps.api.services.errors import ApiError
from apps.daemonapi.views.base import server_version
from apps.labs.models import Lab

logger = logging.getLogger(__name__)

#: Protocol revisions served, oldest first; the last one is offered by default.
SUPPORTED_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
LATEST_VERSION = SUPPORTED_VERSIONS[-1]

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = (
    -32700,
    -32600,
    -32601,
    -32602,
    -32603,
)
#: Resource not found (MCP).
RESOURCE_NOT_FOUND = -32002

USER_GUIDE_URI = "netstudio://docs/user-guide"
CLAB_URI = re.compile(r"^netstudio://labs/(\d+)/clab\.yml\Z")
#: Most labs listed by ``resources/list`` (the template reaches the others).
MAX_LISTED_LABS = 200

INSTRUCTIONS = (
    "NetStudio manages containerlab labs on lab hosts. Typical flow: list_hosts and"
    " list_templates, create_lab, add_node and add_link (topology edits are version checked:"
    " on conflict read get_topology again), validate_lab, start_lab then wait_operation until"
    " it ends, lab_state and lab_access to reach the nodes, node_config to extract or upload"
    " configurations, git_commit to save them in the linked repository. You act as the user"
    " of the API token, with their role and lab shares."
)


class RpcError(Exception):
    """A JSON-RPC error to answer."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        """Keep the code, the message and optional data."""
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def error_message(message_id, code: int, text: str, data: Any = None) -> dict:
    """Return a JSON-RPC error response."""
    error = {"code": code, "message": text}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": message_id, "error": error}


def handle(caller: Caller, message: Any, request_id: str = "") -> dict | None:
    """Answer one JSON-RPC message; None for a notification or a response (no answer)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return error_message(None, INVALID_REQUEST, "Not a JSON-RPC 2.0 message.")
    method = message.get("method")
    if "id" not in message:
        # A notification (notifications/initialized, cancelled...): no answer.
        return None
    if method is None and ("result" in message or "error" in message):
        # A response of the client (to a request this server never sends): no answer.
        return None
    message_id = message["id"]
    if not isinstance(message_id, str | int) or isinstance(message_id, bool):
        return error_message(None, INVALID_REQUEST, "The id must be a string or an integer.")
    if not isinstance(method, str):
        return error_message(message_id, INVALID_REQUEST, "The method must be a string.")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return error_message(message_id, INVALID_PARAMS, "params must be an object.")
    handler = METHODS.get(method)
    if handler is None:
        return error_message(message_id, METHOD_NOT_FOUND, f"Method not found: {method}")
    try:
        result = handler(caller, params)
    except RpcError as error:
        return error_message(message_id, error.code, error.message, error.data)
    except Exception:
        logger.exception("MCP %s failed", method)
        return error_message(
            message_id, INTERNAL_ERROR, f"Internal error, see the NetStudio log ({request_id})."
        )
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def initialize(caller: Caller, params: dict) -> dict:
    """Agree on a protocol version and describe the server."""
    asked = params.get("protocolVersion")
    version = asked if asked in SUPPORTED_VERSIONS else LATEST_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {
            "tools": {"listChanged": False},
            "resources": {"listChanged": False, "subscribe": False},
        },
        "serverInfo": {"name": "netstudio", "title": "NetStudio", "version": server_version()},
        "instructions": INSTRUCTIONS,
    }


def ping(caller: Caller, params: dict) -> dict:
    """Answer a ping."""
    return {}


def tools_list(caller: Caller, params: dict) -> dict:
    """Return every tool (one page: the list is short)."""
    return {"tools": [tool.definition() for tool in TOOLS]}


def _result(data: Any, *, error: bool = False) -> dict:
    """Return a tool result: the JSON as text, and as ``structuredContent``."""
    structured = data if isinstance(data, dict) else {"results": data}
    text = json.dumps(structured, indent=1, ensure_ascii=False, default=str)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
        "isError": error,
    }


def tools_call(caller: Caller, params: dict) -> dict:
    """Run a tool; its refusals come back as a result with ``isError``."""
    name = params.get("name")
    tool = BY_NAME.get(name) if isinstance(name, str) else None
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, "arguments must be an object.")
    wrong = problems(tool.definition()["inputSchema"], arguments)
    if wrong:
        problem = {"code": "bad_arguments", "message": " ".join(wrong), "details": wrong}
        return _result({"error": problem}, error=True)
    if tool.writes and not caller.token.can_write:
        problem = {"code": "read_only_token", "message": READ_SCOPE, "details": None}
        return _result({"error": problem}, error=True)
    try:
        data = tool.run(caller, arguments)
    except ApiError as error:
        return _result({"error": error.as_dict()}, error=True)
    return _result(data)


def resources_list(caller: Caller, params: dict) -> dict:
    """Return the user guide and the ``.clab.yml`` of the labs the caller can read."""
    labs = Lab.objects.visible_to(caller.user).order_by("name", "id")[:MAX_LISTED_LABS]
    return {
        "resources": [
            {
                "uri": USER_GUIDE_URI,
                "name": "user-guide",
                "title": "NetStudio user guide",
                "mimeType": "text/markdown",
            },
            *(
                {
                    "uri": f"netstudio://labs/{lab.pk}/clab.yml",
                    "name": f"{lab.name}.clab.yml",
                    "title": f"containerlab topology of {lab.name}",
                    "mimeType": "application/yaml",
                }
                for lab in labs
            ),
        ]
    }


def resource_templates(caller: Caller, params: dict) -> dict:
    """Return the template of the lab topology files."""
    return {
        "resourceTemplates": [
            {
                "uriTemplate": "netstudio://labs/{lab_id}/clab.yml",
                "name": "lab-clab-yml",
                "title": "containerlab topology of a lab",
                "mimeType": "application/yaml",
            }
        ]
    }


def user_guide() -> str:
    """Return the user guide (``guides/user-guide.md``, copied into the image)."""
    path = settings.BASE_DIR / "guides" / "user-guide.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return "The user guide is not installed with this server."


def resources_read(caller: Caller, params: dict) -> dict:
    """Read one resource; an unknown one (or a lab the caller cannot read) is not found."""
    uri = params.get("uri")
    if not isinstance(uri, str):
        raise RpcError(INVALID_PARAMS, "uri must be a string.")
    if uri == USER_GUIDE_URI:
        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": user_guide()}]}
    match = CLAB_URI.match(uri)
    if match:
        try:
            lab_for(caller, match.group(1))
            _, text = lab_actions.clab_yaml(caller, match.group(1))
        except ApiError:
            raise RpcError(RESOURCE_NOT_FOUND, "Resource not found", {"uri": uri}) from None
        return {"contents": [{"uri": uri, "mimeType": "application/yaml", "text": text}]}
    raise RpcError(RESOURCE_NOT_FOUND, "Resource not found", {"uri": uri})


METHODS = {
    "initialize": initialize,
    "ping": ping,
    "tools/list": tools_list,
    "tools/call": tools_call,
    "resources/list": resources_list,
    "resources/templates/list": resource_templates,
    "resources/read": resources_read,
}
