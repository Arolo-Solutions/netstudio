"""MCP tools of image builds (administrators): the REST endpoints under
``/images/build-sources`` and ``/images/builds``, one action each
(``apps.api.services.actions.builds``), so a tool answers what its endpoint answers.

The vendor file of a build is uploaded with the chunked REST protocol (``/images/uploads``,
``purpose`` ``vendor_file``) or the build dialog: no tool takes a file of gigabytes.
"""

from apps.api.mcp.base import Tool, page
from apps.api.services.actions import builds
from apps.api.views.base import MAX_PAGE_SIZE

SOURCE_ID = {"type": "integer", "description": "Build source id (list_build_sources)."}
BUILD_ID = {"type": "integer", "description": "Build id (list_builds)."}
#: The fields of the build source dialog.
SOURCE = {
    "name": {"type": "string"},
    "url": {
        "type": "string",
        "description": "SSH (git@host:group/repo.git) or HTTPS URL of a vrnetlab repository.",
    },
    "ref": {"type": "string", "description": "Branch or tag the recipes come from."},
    "auth": {
        "enum": ["none", "https_token", "ssh_key"],
        "description": "none: a public HTTPS repository; https_token: username and token;"
        " ssh_key: NetStudio makes a key pair.",
    },
    "username": {"type": ["string", "null"]},
    "token": {
        "type": ["string", "null"],
        "description": "HTTPS token (read_repository), write-only: stored encrypted, never"
        " returned. Left out on a change: kept, unless the URL changes.",
    },
    "scan": {
        "type": "boolean",
        "description": "Scan the branch now. Whoever can push to it runs code as root on the"
        " build hosts: check it first.",
    },
}
PAGING = {
    "page": {"type": "integer", "minimum": 1},
    "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
}


def _without(args: dict, *names: str) -> dict:
    """Return ``args`` without the ``names`` (the ids of the path)."""
    return {key: value for key, value in args.items() if key not in names}


BUILD_TOOLS: tuple[Tool, ...] = (
    Tool(
        "list_build_sources",
        "List build sources",
        "List the Git repositories of vrnetlab recipes images are built from: URL (no user"
        " info), branch or tag, auth, has_token (a token is stored; it is never returned), the"
        " public SSH key to add as a deploy key, the commit and recipe count of the last scan."
        " Administrators.",
        {},
        lambda caller, args: builds.list_sources(caller),
    ),
    Tool(
        "get_build_source",
        "Get a build source",
        "Read one build source, as list_build_sources gives it. Administrators.",
        {"source_id": SOURCE_ID},
        lambda caller, args: builds.get_source(caller, args.get("source_id")),
        required=("source_id",),
    ),
    Tool(
        "add_build_source",
        "Add a build source",
        "Add a vrnetlab repository, as its dialog; left out, the fields take the upstream"
        " vrnetlab of the dialog. A new SSH source gets a key pair (key_generated): add"
        " ssh_public_key on the repository as a read-only deploy key, then"
        " scan_build_source. Another is scanned at once with scan true. Administrators.",
        SOURCE,
        lambda caller, args: builds.create_source(caller, args),
        writes=True,
    ),
    Tool(
        "set_build_source",
        "Change a build source",
        "Change a build source: only the fields given change; the token must be given again"
        " when the URL changes; scan true scans it again. Administrators.",
        {"source_id": SOURCE_ID, **SOURCE},
        lambda caller, args: builds.update_source(
            caller, args.get("source_id"), _without(args, "source_id")
        ),
        required=("source_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_build_source",
        "Delete a build source",
        "Delete a build source, its credentials and its cache; the images and builds made from"
        " it stay. Refused while one of its builds runs. Administrators. Destructive.",
        {"source_id": SOURCE_ID},
        lambda caller, args: builds.delete_source(caller, args.get("source_id")),
        required=("source_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "scan_build_source",
        "Scan a build source",
        "Fetch the branch or tag of a build source and list its recipes again, as Scan."
        " Refused (git_error) when the repository cannot be read. Administrators.",
        {"source_id": SOURCE_ID},
        lambda caller, args: builds.scan_source(caller, args.get("source_id")),
        required=("source_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "list_build_source_refs",
        "List the branches and tags of a build source",
        "List the branches and tags of the repository of a build source (kept 5 minutes; fresh"
        " asks again). Administrators.",
        {"source_id": SOURCE_ID, "fresh": {"type": "boolean"}},
        lambda caller, args: builds.source_refs(
            caller, args.get("source_id"), bool(args.get("fresh"))
        ),
        required=("source_id",),
    ),
    Tool(
        "list_build_recipes",
        "List the recipes of a build source",
        "List the recipes of a scanned build source at its commit: path (the recipe argument of"
        " start_build), label, kind, the disk image it takes and whether make needs /dev/kvm."
        " Administrators.",
        {"source_id": SOURCE_ID},
        lambda caller, args: builds.source_recipes(caller, args.get("source_id")),
        required=("source_id",),
    ),
    Tool(
        "list_vendor_files",
        "List vendor files",
        "List the vendor files uploaded and ready for a build (id: the vendor_upload argument"
        " of start_build), newest first, with their SHA-256. A file is uploaded with the REST"
        " upload protocol or the build dialog, not through a tool. Administrators.",
        {},
        lambda caller, args: builds.vendor_files(caller),
    ),
    Tool(
        "delete_vendor_file",
        "Delete a vendor file",
        "Delete a vendor file and its file on the NetStudio server; the builds that used it keep"
        " its name, size and SHA-256. Refused while a running build uses it. Administrators."
        " Destructive.",
        {"upload_id": {"type": "integer", "description": "Vendor file id (list_vendor_files)."}},
        lambda caller, args: builds.delete_vendor_file(caller, args.get("upload_id")),
        required=("upload_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_builds",
        "List builds",
        "List the image builds, newest first: status, recipe, version, image, host, options and"
        " operation. Paged. Administrators.",
        PAGING,
        lambda caller, args: page(args, builds.build_rows(caller), builds.build_row),
    ),
    Tool(
        "get_build",
        "Get a build",
        "Read one build with its operation; the build log is the operation log"
        " (wait_operation). Administrators.",
        {"build_id": BUILD_ID},
        lambda caller, args: builds.get_build(caller, args.get("build_id")),
        required=("build_id",),
    ),
    Tool(
        "start_build",
        "Build an image",
        "Build an image from a vrnetlab recipe on a lab host, as the build dialog: source,"
        " recipe (list_build_recipes), vendor_upload (list_vendor_files), version, host (a host"
        " with an active daemon); disk_filename and target_reference take what the dialog"
        " proposes when left out. Options: keep_on_host, keep_vendor_file, push_registry with"
        " push_reference, update_template with template (left out: the first template of the"
        " kind, or one created). Refused with the reason when a check of the host fails or a"
        " build already runs on it. The recipe runs as root on the host. Returns the build and"
        " its operation (wait_operation). Administrators.",
        {
            "source": SOURCE_ID,
            "recipe": {"type": "string"},
            "vendor_upload": {"type": "integer", "description": "Vendor file id."},
            "version": {"type": "string"},
            "host": {"type": "integer", "description": "Build host id (list_hosts)."},
            "disk_filename": {"type": "string"},
            "target_reference": {"type": "string", "description": "repository:tag."},
            "keep_on_host": {"type": "boolean"},
            "keep_vendor_file": {"type": "boolean"},
            "push_registry": {"type": ["integer", "null"], "description": "Registry id."},
            "push_reference": {"type": "string"},
            "update_template": {"type": "boolean"},
            "template": {"type": ["integer", "null"], "description": "Template id."},
        },
        lambda caller, args: builds.start_build(caller, args),
        required=("source", "recipe", "vendor_upload", "version", "host"),
        writes=True,
    ),
    Tool(
        "cancel_build",
        "Cancel a build",
        "Cancel a build that is preparing or building: its operation ends cancelled and the"
        " daemon stops make. Refused once the image is in the library. Administrators."
        " Destructive.",
        {"build_id": BUILD_ID},
        lambda caller, args: builds.cancel_build(caller, args.get("build_id")),
        required=("build_id",),
        writes=True,
        destructive=True,
    ),
)
