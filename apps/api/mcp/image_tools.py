"""MCP tools of image administration (administrators): the REST endpoints of the Library rows
(``/images/<id>``) and of the registries (``/images/registries``), one action each
(``apps.api.services.actions.images``), so a tool answers what its endpoint answers.

No tool uploads an image archive or a vendor file: a file of gigabytes is not sent through tool
arguments. Upload it with the chunked REST protocol (``/images/uploads``) or the Images page,
then use the tools on what it added.
"""

from apps.api.mcp.base import Tool
from apps.api.services.actions import images

REGISTRY_ID = {"type": "integer", "description": "Registry id (list_registries)."}
#: The fields of the registry dialog.
REGISTRY = {
    "name": {"type": "string"},
    "url": {
        "type": "string",
        "description": "Registry host and optional port, without scheme: ghcr.io, registry:5000.",
    },
    "auth": {"enum": ["anonymous", "basic", "token"], "description": "Default anonymous."},
    "username": {"type": ["string", "null"]},
    "secret": {
        "type": ["string", "null"],
        "description": "Password or access token, write-only: stored encrypted, never returned."
        " Left out on a change: the stored one is kept, unless the URL or auth changes.",
    },
}


def _without(args: dict, *names: str) -> dict:
    """Return ``args`` without the ``names`` (the ids of the path)."""
    return {key: value for key, value in args.items() if key not in names}


IMAGE_ID = {"type": "integer", "description": "Image id (list_images)."}

IMAGE_TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_image",
        "Get an image",
        "Read one image of the library as its Library row shows it: reference, image id, size,"
        " source, status, vendor and OS (platform), update state, the hosts it is present on,"
        " the templates and labs that name it, the build that made it, each host with whether"
        " it can receive the image (hosts: push with add_host_image), and why it cannot be"
        " deleted (delete_refused). Administrators.",
        {"image_id": IMAGE_ID},
        lambda caller, args: images.get_image(caller, args.get("image_id")),
        required=("image_id",),
    ),
    Tool(
        "set_image_platform",
        "Set the vendor and OS of an image",
        "Set the vendor and the OS / model of an image, as its Vendor and OS dialog: only the"
        " fields given change; an empty value shows the derived one again. Administrators.",
        {
            "image_id": IMAGE_ID,
            "vendor": {"type": ["string", "null"]},
            "os_model": {"type": ["string", "null"]},
        },
        lambda caller, args: images.set_image_platform(
            caller, args.get("image_id"), _without(args, "image_id")
        ),
        required=("image_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_image",
        "Delete an image",
        "Delete an image from the library with its older copies and their archives. Refused"
        " (refused, with the reason) while a template or a lab names it, while it is being"
        " pulled, while a host holds it (remove_host_image first) or a transfer runs."
        " Administrators. Destructive, cannot be undone.",
        {"image_id": IMAGE_ID},
        lambda caller, args: images.delete_image(caller, args.get("image_id")),
        required=("image_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "check_image",
        "Check an image for an update",
        "Compare an image pulled from a registry with its tag in the registry now, as Check for"
        " updates; the result is recorded (update_available) and returned. Refused for an"
        " uploaded or built image. Administrators.",
        {"image_id": IMAGE_ID},
        lambda caller, args: images.check_image(caller, args.get("image_id")),
        required=("image_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "repull_image",
        "Pull an image again",
        "Pull the tag of an image again from its registry, as Pull again: the new copy replaces"
        " it once pulled, and labs use it from their next start. Returns the new image"
        " (pulling) and the operation (wait_operation). Refused (busy) while a pull of it runs."
        " Administrators.",
        {"image_id": IMAGE_ID},
        lambda caller, args: images.repull_image(caller, args.get("image_id")),
        required=("image_id",),
        writes=True,
    ),
    Tool(
        "list_registries",
        "List registries",
        "List the registries images are pulled from, default first, as the Registries tab:"
        " URL, authentication, has_secret (a password or token is stored; it is never"
        " returned), the last connection test and the live images pulled from each."
        " Administrators.",
        {},
        lambda caller, args: images.list_registries(caller),
    ),
    Tool(
        "get_registry",
        "Get a registry",
        "Read one registry, as list_registries gives it. Administrators.",
        {"registry_id": REGISTRY_ID},
        lambda caller, args: images.get_registry(caller, args.get("registry_id")),
        required=("registry_id",),
    ),
    Tool(
        "add_registry",
        "Declare a registry",
        "Declare a Docker registry, as the registry dialog: name, url, auth (anonymous,"
        " basic: user and password, token: user and access token), username and secret with"
        " credentials. It is tested once saved: test says how it went. The secret is"
        " write-only. Administrators.",
        REGISTRY,
        lambda caller, args: images.create_registry(caller, args),
        required=("name", "url"),
        writes=True,
    ),
    Tool(
        "set_registry",
        "Change a registry",
        "Change a registry: only the fields given change. The secret must be given again when"
        " the URL or the authentication type changes. It is tested once saved. Administrators.",
        {"registry_id": REGISTRY_ID, **REGISTRY},
        lambda caller, args: images.update_registry(
            caller, args.get("registry_id"), _without(args, "registry_id")
        ),
        required=("registry_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_registry",
        "Delete a registry",
        "Delete a registry and its stored credentials. Its images stay in the library but can"
        " no longer be checked for updates or pulled again. Administrators. Destructive.",
        {"registry_id": REGISTRY_ID},
        lambda caller, args: images.delete_registry(caller, args.get("registry_id")),
        required=("registry_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "test_registry",
        "Test a registry",
        "Test the connection of a registry with its stored credentials, as Test on the"
        " Registries tab; the result is recorded (last_test) and returned (test)."
        " Administrators.",
        {"registry_id": REGISTRY_ID},
        lambda caller, args: images.test_registry(caller, args.get("registry_id")),
        required=("registry_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "list_registry_repositories",
        "List the repositories of a registry",
        "Search the repositories of a registry, as the pull dialog: q is a name, a folder"
        " prefix (netos/) or a full reference; Docker Hub needs 2 characters. Returns 50"
        " images at most (truncated), the folders under the prefix, or a message when the"
        " registry does not list them (type the repository then). Asks the registry, which"
        " may take up to 10 s. Administrators.",
        {"registry_id": REGISTRY_ID, "q": {"type": "string"}},
        lambda caller, args: images.registry_repositories(
            caller, args.get("registry_id"), str(args.get("q") or "")
        ),
        required=("registry_id",),
    ),
    Tool(
        "list_registry_tags",
        "List the tags of a repository",
        "List the tags of a repository of a registry, newest first (300 at most), with the tag"
        " a pull takes by default and those already in the library (in_library); pull one"
        " with pull_image. Administrators.",
        {"registry_id": REGISTRY_ID, "repository": {"type": "string"}},
        lambda caller, args: images.registry_tags(
            caller, args.get("registry_id"), str(args.get("repository") or "")
        ),
        required=("registry_id", "repository"),
    ),
)
