"""End-to-end test of ``/mcp`` with the official MCP Python client.

A live Django server answers the Streamable HTTP client of the ``mcp`` SDK (dev dependency):
the client negotiates (``server/discover`` probe, then the ``initialize`` handshake), lists
the tools and resources, and builds a lab through the tools, with a bearer token.
"""

import asyncio

import httpx2
from django.test import LiveServerTestCase
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from apps.api.tests.helpers import make_token
from apps.hosts.tests.helpers import enroll
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_host, make_user
from apps.labs.tests.topology_data import load_images, make_templates


class McpClientTests(LiveServerTestCase):
    """The ``mcp`` SDK client against the live server."""

    def setUp(self) -> None:
        """A host with the images of the templates, a lab user and a write token."""
        self.host = make_host()
        enroll(self.host)
        make_templates()
        load_images(self.host)
        self.user = make_user("alice")
        self.token = make_token(self.user)

    async def session(self) -> dict:
        """Connect, list, call tools; return what the test checks."""
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
            transport = streamable_http_client(f"{self.live_server_url}/mcp", http_client=http)
            async with Client(transport) as client:
                tools = await client.list_tools()
                resources = await client.list_resources()
                created = await client.call_tool(
                    "create_lab", {"name": "sdk-lab", "host": self.host.name}
                )
                assert not created.is_error, created.structured_content
                lab_id = created.structured_content["id"]
                await client.call_tool("add_node", {"lab_id": lab_id, "template": "srl"})
                await client.call_tool("add_node", {"lab_id": lab_id, "template": "srl"})
                linked = await client.call_tool(
                    "add_link", {"lab_id": lab_id, "a_node": "r1", "b_node": "r2"}
                )
                state = await client.call_tool("lab_state", {"lab_id": lab_id})
                refused = await client.call_tool("get_lab", {"lab_id": 999999})
                guide = await client.read_resource("netstudio://docs/user-guide")
        return {
            "tools": {tool.name for tool in tools.tools},
            "resources": {str(item.uri) for item in resources.resources},
            "lab_id": lab_id,
            "linked": linked,
            "state": state,
            "refused": refused,
            "guide": guide,
        }

    def test_sdk_client(self) -> None:
        """The SDK client connects, lists tools and resources and builds a lab."""
        result = asyncio.run(self.session())
        self.assertIn("add_link", result["tools"])
        self.assertIn("netstudio://docs/user-guide", result["resources"])
        self.assertFalse(result["linked"].is_error)
        self.assertEqual(result["state"].structured_content["lab"]["state"], "draft")
        self.assertTrue(result["refused"].is_error)
        lab = Lab.objects.get(pk=result["lab_id"])
        self.assertEqual(lab.links.count(), 1)
        self.assertEqual(lab.owner, self.user)
        self.assertIn("NetStudio", result["guide"].contents[0].text)
