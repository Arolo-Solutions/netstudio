"""Test helpers of the api app (plain helpers, no factory library)."""

import json

from django.test import Client

from apps.api.models import ApiToken
from apps.api.services.tokens import create_token


def make_token(user, scope: str = ApiToken.Scope.WRITE, name: str = "agent", days=30) -> str:
    """Create a token of ``user`` and return it in clear."""
    return create_token(user, name, scope, days)[1]


class ApiClient:
    """A test client that sends a bearer token and JSON bodies to ``/api/v1/``."""

    def __init__(self, token: str | None) -> None:
        """Keep the token (None: no ``Authorization`` header)."""
        self.client = Client()
        self.token = token

    def headers(self, extra: dict | None = None) -> dict:
        """Return the request headers."""
        headers = dict(extra or {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def call(self, method: str, path: str, data=None, headers: dict | None = None):
        """Send ``method`` to ``/api/v1/<path>`` with ``data`` as JSON."""
        url = path if path.startswith("/") else f"/api/v1/{path}"
        body = json.dumps(data) if data is not None and not isinstance(data, str | bytes) else data
        return getattr(self.client, method)(
            url,
            body if body is not None else "",
            content_type="application/json",
            headers=self.headers(headers),
        )

    def get(self, path: str, **query):
        """``GET`` with a query string."""
        url = path if path.startswith("/") else f"/api/v1/{path}"
        return self.client.get(url, query, headers=self.headers())

    def post(self, path: str, data=None, **kwargs):
        """``POST`` JSON."""
        return self.call("post", path, data, **kwargs)

    def put(self, path: str, data=None):
        """``PUT`` JSON."""
        return self.call("put", path, data)

    def patch(self, path: str, data=None):
        """``PATCH`` JSON."""
        return self.call("patch", path, data)

    def delete(self, path: str):
        """``DELETE``."""
        return self.call("delete", path)

    def multipart(self, path: str, data: dict):
        """``POST`` a multipart body (files as ``SimpleUploadedFile``)."""
        return self.client.post(f"/api/v1/{path}", data, headers=self.headers())


class McpClient(ApiClient):
    """A test client of ``/mcp`` that numbers its JSON-RPC requests."""

    def __init__(self, token: str | None) -> None:
        """Start the ids at 1."""
        super().__init__(token)
        self.next_id = 0

    def rpc(self, method: str, params: dict | None = None, headers: dict | None = None):
        """Send one JSON-RPC request; return the HTTP response."""
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        return self.client.post(
            "/mcp",
            json.dumps(message),
            content_type="application/json",
            headers=self.headers(headers),
        )

    def tool(self, tool_name: str, /, **arguments) -> dict:
        """Call a tool and return its result (``structuredContent``, ``isError``)."""
        response = self.rpc("tools/call", {"name": tool_name, "arguments": arguments})
        assert response.status_code == 200, response.content
        body = response.json()
        assert "result" in body, body
        return body["result"]
