"""MCP tools of the Git sources of packs (administrators): one REST endpoint of
``/pack-sources`` each, so a tool answers what its endpoint answers. The older
``pack_source`` tool (one ``action`` argument) stays for the clients that use it."""

from apps.api.mcp.base import Tool
from apps.api.services.actions import packs

SOURCE_ID = {"type": "integer", "description": "Source id (list_pack_sources)."}
#: The fields of the source dialog.
SOURCE = {
    "name": {"type": "string"},
    "url": {
        "type": "string",
        "description": "SSH (git@host:group/repo.git) or HTTPS URL of the repository.",
    },
    "default_ref": {"type": "string", "description": "Default branch (default main)."},
    "auth": {
        "enum": ["https_token", "ssh_key", "none"],
        "description": "https_token (default): username and token; ssh_key: NetStudio makes a"
        " key pair; none: a public HTTPS repository.",
    },
    "username": {"type": ["string", "null"]},
    "token": {
        "type": ["string", "null"],
        "description": "HTTPS token (read_repository), write-only: stored encrypted, never"
        " returned. Left out on a change: kept, unless the URL changes.",
    },
}
#: What a tool that saves a source says about what follows.
SAVED = (
    " A new SSH source gets a key pair (key_generated): add ssh_public_key on the repository as"
    " a read-only deploy key, then read it (pack_source action refresh). Another source is read"
    " at once (read, or read_error): a pack per folder with a pack.json on the default branch."
)

PACK_SOURCE_TOOLS: tuple[Tool, ...] = (
    Tool(
        "list_pack_sources",
        "List pack sources",
        "List the Git sources of packs: URL (no user info), default branch, auth, has_token (a"
        " token is stored; it is never returned), the public SSH key, the server key and the"
        " last read. Administrators.",
        {},
        lambda caller, args: packs.list_sources(caller),
    ),
    Tool(
        "get_pack_source",
        "Get a pack source",
        "Read one Git source of packs, as list_pack_sources gives it. Administrators.",
        {"source_id": SOURCE_ID},
        lambda caller, args: packs.get_source(caller, args.get("source_id")),
        required=("source_id",),
    ),
    Tool(
        "add_pack_source",
        "Add a pack source",
        "Add a Git repository packs are read from, as its dialog: name, url, default_ref,"
        " auth, username and token." + SAVED + " Administrators.",
        SOURCE,
        lambda caller, args: packs.create_source(caller, args),
        required=("name", "url"),
        writes=True,
    ),
    Tool(
        "set_pack_source",
        "Change a pack source",
        "Change a Git source of packs: only the fields given change; the token must be given"
        " again when the URL changes." + SAVED + " Destructive: a pack whose folder is not on"
        " the new URL or branch is removed, unless a lab applies it. Administrators.",
        {"source_id": SOURCE_ID, **SOURCE},
        lambda caller, args: packs.update_source(
            caller, args.get("source_id"), {k: v for k, v in args.items() if k != "source_id"}
        ),
        required=("source_id",),
        writes=True,
        destructive=True,
    ),
)
