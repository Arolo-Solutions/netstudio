"""What every MCP tool module shares: the ``Tool`` declaration, the common argument schemas and
the paging of the list tools."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from apps.api.services.access import Caller
from apps.api.services.errors import BadRequest
from apps.api.views.base import PAGE_SIZE, page_of


@dataclass(frozen=True)
class Tool:
    """One MCP tool: its schema, what it changes and the action it runs."""

    name: str
    title: str
    description: str
    properties: dict
    run: Callable[[Caller, dict], Any]
    required: tuple[str, ...] = ()
    writes: bool = False
    destructive: bool = False
    idempotent: bool = False
    #: Checked by the action itself (a tool that reads or writes depending on its arguments).
    mixed: bool = False
    extra: dict = field(default_factory=dict)

    def definition(self) -> dict:
        """Return the tool as ``tools/list`` gives it."""
        schema = {"type": "object", "properties": self.properties, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": not (self.writes or self.mixed),
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": False,
            },
        }


LAB_ID = {"type": "integer", "description": "Lab id (list_labs)."}
NODE = {"type": "string", "description": "Node name (or id)."}
EXPECTED = {
    "type": "integer",
    "description": "topology_version you read (get_topology); the edit is refused with"
    " conflict when the topology changed since. Default: the version loaded now.",
}
STRINGS = {"type": "array", "items": {"type": "string"}}


def page(args: dict, rows, serialize) -> dict:
    """Return one page of ``rows`` for a list tool (``page``, ``page_size``), as the REST
    lists: same keys, same default and maximum, the last page past the end."""
    page, size = args.get("page") or 1, args.get("page_size") or PAGE_SIZE
    if not isinstance(page, int) or not isinstance(size, int):
        raise BadRequest("page and page_size must be integers.")
    return page_of(rows, page, size, serialize)
