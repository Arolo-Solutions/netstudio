"""MCP tools of the templates (administrators): one REST endpoint of
``/templates`` each (``apps.api.services.actions.templates``), so a tool answers what
its endpoint answers. ``list_templates`` (every role, the studio palette) is in ``tools.py``.

The license file and the icon are small files sent in the arguments, as the REST body: text
``content`` or ``content_base64``, 256 KB at most each, as on the template page.
"""

from apps.api.mcp.base import STRINGS, Tool
from apps.api.services.actions import templates
from apps.catalog.models import Template, TemplateService

TEMPLATE_ID = {"type": "integer", "description": "Template id (list_templates)."}
NUMBER = {"type": ["number", "string"]}
TEXT = {"type": ["string", "null"]}
FILE = {
    "type": ["object", "null"],
    "properties": {
        "name": {"type": "string"},
        "content": {"type": "string", "description": "The file as text."},
        "content_base64": {"type": "string", "description": "The file as base64 (an image)."},
    },
    "required": ["name"],
    "additionalProperties": False,
}


def _rows(columns: dict) -> dict:
    """Return the schema of a list of rows with ``columns``."""
    return {
        "type": "array",
        "items": {"type": "object", "properties": columns, "additionalProperties": False},
    }


#: The fields of the template page.
TEMPLATE = {
    "name": {"type": "string"},
    "vendor": {"type": "string"},
    "category": {"enum": Template.Category.values},
    "netmap_type": {
        "enum": Template.NetmapType.values,
        "description": "The icon on the map; default: the category's.",
    },
    "kind": {
        "type": "string",
        "description": "containerlab kind (get_template_defaults lists them).",
    },
    "default_image": {"type": "string", "description": "A ready image reference of the library."},
    "allowed_images": {**STRINGS, "description": "More references a node may take."},
    "if_pattern": {"type": "string", "description": "e1-{n}: {n} is the interface number."},
    "if_start": {"enum": [0, 1]},
    "if_max": {"type": ["integer", "string"]},
    "cpu": {**NUMBER, "description": "vCPU, e.g. 2 or 0.5."},
    "memory_gb": {**NUMBER, "description": "GB, e.g. 4 or 1.5."},
    "allow_any_image": {"type": "boolean", "description": "Apps only."},
    "startup_config": {**TEXT, "description": "{{ node_name }} becomes the node name."},
    "credentials_username": TEXT,
    "credentials_password": {
        **TEXT,
        "description": "Password of the default login of the image; shown to users.",
    },
    "credentials_hint": TEXT,
    "clab_type": TEXT,
    "console_command": TEXT,
    "config_extraction": {"type": "boolean"},
    "services": _rows(
        {
            "service": {"enum": TemplateService.Service.values},
            "port": {"type": ["integer", "string"]},
            "protocol": {"enum": ["tcp", "udp"]},
            "default_on": {"type": "boolean"},
            "enable": {"type": "string"},
        }
    ),
    "port_forwards": _rows(
        {
            "port": {"type": ["integer", "string"]},
            "protocol": {"enum": ["tcp", "udp"]},
            "description": {"type": "string"},
            "web": {
                "enum": ["", "none", "http", "https"],
                "description": "Web app of the lab gateway; absent or empty: unchanged.",
            },
        }
    ),
    "env": _rows({"key": {"type": "string"}, "value": {"type": "string"}}),
    "volumes": _rows({"name": {"type": "string"}, "path": {"type": "string"}}),
    "license_file": {
        **FILE,
        "description": "License file (text), write-only: stored encrypted, never returned.",
    },
    "license_remove": {"type": "boolean"},
    "icon_file": {**FILE, "description": "Custom icon: SVG, PNG, JPEG, GIF or WebP."},
    "icon_remove": {"type": "boolean"},
}


def _without(args: dict, *names: str) -> dict:
    """Return ``args`` without the ``names`` (the ids of the path)."""
    return {key: value for key, value in args.items() if key not in names}


TEMPLATE_TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_template",
        "Get a template",
        "Read one template as its page shows it: identity, images, interfaces, resources,"
        " default login (the image's, shown to users), startup configuration, management"
        " services, port forwards, environment, volumes, has_license and its file name (never"
        " the license), the custom icon, and what uses it (usage, delete_refused)."
        " Administrators.",
        {"template_id": TEMPLATE_ID},
        lambda caller, args: templates.get_template(caller, args.get("template_id")),
        required=("template_id",),
    ),
    Tool(
        "get_template_defaults",
        "Get the template defaults",
        "What the template page fills when a kind or a category is picked: per containerlab"
        " kind its vendor, interfaces, login, type, console, extraction, resources and the"
        " library image it proposes; per category its icon, management services and"
        " extraction. add_template applies them to the fields left out. Administrators.",
        {},
        lambda caller, args: templates.template_defaults(caller),
    ),
    Tool(
        "add_template",
        "Create a template",
        "Create a template with the fields of its page, checked by its form. A field left"
        " out takes what the page fills for the kind and the category (get_template_defaults);"
        " cpu and memory_gb are needed for a kind that gives none. Rows (services,"
        " port_forwards, env, volumes) are lists of objects; volumes for apps only. The license"
        " file is write-only. Administrators.",
        TEMPLATE,
        lambda caller, args: templates.create_template(caller, args),
        required=("name", "kind", "if_max"),
        writes=True,
    ),
    Tool(
        "set_template",
        "Change a template",
        "Change a template: only the fields given change; a list of rows given replaces"
        " the rows. The license and the icon are kept unless replaced or removed"
        " (license_remove, icon_remove). Applies to nodes created afterwards: existing nodes"
        " keep their settings. Administrators.",
        {"template_id": TEMPLATE_ID, **TEMPLATE},
        lambda caller, args: templates.update_template(
            caller, args.get("template_id"), _without(args, "template_id")
        ),
        required=("template_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "set_template_enabled",
        "Enable or disable a template",
        "Show a template in the studio palette, or hide it; labs keep their nodes. Administrators.",
        {"template_id": TEMPLATE_ID, "enabled": {"type": "boolean"}},
        lambda caller, args: templates.set_template_enabled(
            caller, args.get("template_id"), _without(args, "template_id")
        ),
        required=("template_id", "enabled"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_template",
        "Delete a template",
        "Delete a template no lab and no stack uses (in_use otherwise: disable it"
        " instead); its images stay in the library. Administrators. Destructive, cannot be"
        " undone.",
        {"template_id": TEMPLATE_ID},
        lambda caller, args: templates.delete_template(caller, args.get("template_id")),
        required=("template_id",),
        writes=True,
        destructive=True,
    ),
)
