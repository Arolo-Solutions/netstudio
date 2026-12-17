"""The documentation of the MCP tools follows the code: every tool of the server is named in the
tool table of the technical specifications, and the table names no tool that does not exist.
(The REST routes and the OpenAPI document are compared by ``test_openapi.py``.)"""

import re
import unittest
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from apps.api.mcp.tools import TOOLS

SPECS = Path(settings.BASE_DIR) / "docs" / "technical-specs.md"
#: The header of the tool table, and the text that follows the table.
TABLE_HEAD = "| Tool | Does | Writes |"
TABLE_END = "\n\n"


def documented_tools() -> set[str]:
    """Return the tool names in the first column of the tool table of the specifications."""
    text = SPECS.read_text(encoding="utf-8")
    start = text.index(TABLE_HEAD)
    table = text[start : text.index(TABLE_END, start)]
    names: set[str] = set()
    for line in table.splitlines()[2:]:
        first = line.split("|")[1] if line.startswith("|") else ""
        names.update(re.findall(r"`([a-z_]+)`", first))
    return names


@unittest.skipUnless(SPECS.is_file(), "the specifications live in a separate private repository")
class McpToolTableTests(SimpleTestCase):
    """The tool table of the technical specifications and ``apps.api.mcp.tools.TOOLS``."""

    def test_every_tool_is_documented(self) -> None:
        """A tool missing from the table fails, by name."""
        missing = sorted({tool.name for tool in TOOLS} - documented_tools())
        self.assertEqual(missing, [], "MCP tools missing from the tool table of the specs")

    def test_no_documented_tool_is_gone(self) -> None:
        """A name in the table that is no tool fails, by name."""
        gone = sorted(documented_tools() - {tool.name for tool in TOOLS})
        self.assertEqual(gone, [], "The tool table of the specs names tools that do not exist")
