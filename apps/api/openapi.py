"""OpenAPI 3.1 document of the public API, served at ``/api/v1/openapi.json``.

Written by hand next to the URLs; ``tests/test_openapi.py`` checks that it is a valid
OpenAPI 3.1 document and that its paths and methods are exactly those of ``apps.api.urls``.
"""

from functools import cache

from django.conf import settings
from django.utils.module_loading import import_string

from apps.daemonapi.views.base import server_version

ERROR = {"$ref": "#/components/schemas/Error"}
OBJECT = {"type": "object", "additionalProperties": True}
STATUS_TEXT = {
    200: "OK",
    201: "Created",
    202: "Accepted: the operation is queued",
    400: "Malformed request",
    401: "Missing, unknown, expired or revoked token",
    403: "Not allowed (role, lab access or read-only token)",
    404: "No such object, or none the user may see",
    409: "Conflict with the state of the object",
    413: "Body too large",
    422: "Values refused",
    429: "Rate limited (Retry-After)",
}


def _responses(ok: int = 200, body: dict | None = None, errors=(400, 401, 403, 404, 429)):
    """Return the responses of an operation: ``ok`` with ``body``, then the errors."""
    content = {"application/json": {"schema": body or OBJECT}}
    responses = {str(ok): {"description": STATUS_TEXT[ok], "content": content}}
    for status in errors:
        responses[str(status)] = {
            "description": STATUS_TEXT[status],
            "content": {"application/json": {"schema": ERROR}},
        }
    return responses


def _op(
    summary: str,
    tag: str,
    *,
    ok=200,
    body=None,
    request=None,
    errors=None,
    params=(),
    description: str = "",
):
    """Return one operation object; ``description`` says more than the summary (what is refused,
    and whether the answer holds a secret)."""
    operation = {
        "summary": summary,
        "tags": [tag],
        "responses": _responses(ok, body, errors or (400, 401, 403, 404, 429)),
    }
    if description:
        operation["description"] = description
    if request is not None:
        operation["requestBody"] = request
    if params:
        operation["parameters"] = list(params)
    return operation


def _json(schema: dict, required: bool = True) -> dict:
    """Return a JSON request body."""
    return {"required": required, "content": {"application/json": {"schema": schema}}}


def _path_param(name: str, kind: str = "integer", description: str = "") -> dict:
    """Return a path parameter."""
    return {
        "name": name,
        "in": "path",
        "required": True,
        "schema": {"type": kind},
        "description": description or name,
    }


def _query(name: str, kind: str, description: str) -> dict:
    """Return a query parameter."""
    return {
        "name": name,
        "in": "query",
        "required": False,
        "schema": {"type": kind},
        "description": description,
    }


LAB_ID = _path_param("lab_id", description="Lab id")
PAGE = [
    _query("page", "integer", "Page number, from 1"),
    _query("page_size", "integer", "Rows per page, 1 to 200 (default 50)"),
]
PAGE_BODY = {"$ref": "#/components/schemas/Page"}
LAB_ACTION = {
    "type": "object",
    "properties": {
        "update_images": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "start: references to pull first; null follows the lab setting",
        },
        "mode": {
            "enum": ["destroy", "pause"],
            "description": (
                "stop: `destroy` (default) stops the lab: containers removed, the lab, its"
                " configurations and volumes kept; `pause` keeps the containers"
            ),
        },
        "extract_configs": {"type": "boolean", "description": "stop, pause, apply"},
    },
}


def _lab_action(summary: str) -> dict:
    """Return a lifecycle action: 202 with the operation."""
    return {
        "post": _op(
            summary,
            "Lifecycle",
            ok=202,
            body={"$ref": "#/components/schemas/Queued"},
            request=_json(LAB_ACTION, required=False),
            errors=(400, 401, 403, 404, 409, 429),
            params=[LAB_ID],
        )
    }


def _lab_answer(summary: str, *, ok: int) -> dict:
    """Return the answer to an operation waiting after a failed extraction (no body)."""
    return {
        "post": _op(
            summary,
            "Lifecycle",
            ok=ok,
            body={"$ref": "#/components/schemas/Queued"},
            errors=(401, 403, 404, 409, 429),
            params=[LAB_ID],
        )
    }


def _node_action(summary: str, properties: dict) -> dict:
    """Return the path item of an action on one node: 202 with the operation."""
    return {
        "post": _op(
            summary,
            "Lifecycle",
            ok=202,
            body={"$ref": "#/components/schemas/Queued"},
            errors=(400, 401, 403, 404, 409, 429),
            params=[LAB_ID, _path_param("node", "string", "Node name or id")],
            request=_json({"type": "object", "properties": properties}, required=False),
        )
    }


def _instance_post(summary: str, *, queued: bool = False):
    """Return the path item of a POST on one stack instance."""
    return {
        "post": _op(
            summary,
            "Instances",
            ok=202 if queued else 200,
            body={"$ref": "#/components/schemas/Queued"} if queued else None,
            errors=(400, 401, 403, 404, 409, 422, 429),
            params=[LAB_ID, _path_param("instance", "string", "Instance name or id")],
        )
    }


def _lab_pack_post(summary: str, properties=None):
    """Return the path item of a POST on one pack of a lab."""
    return {
        "post": _op(
            summary,
            "Packs",
            errors=(400, 401, 403, 404, 409, 422, 429),
            params=[LAB_ID, _path_param("pack_id")],
            request=_json({"type": "object", "properties": properties}, required=False)
            if properties
            else None,
        )
    }


def _instance_put(summary: str, properties: dict):
    """Return the path item of a PUT on one stack instance."""
    return {
        "put": _op(
            summary,
            "Instances",
            errors=(400, 401, 403, 404, 409, 422, 429),
            params=[LAB_ID, _path_param("instance", "string", "Instance name or id")],
            request=_json({"type": "object", "properties": properties}),
        )
    }


def _volume_post(summary: str):
    """Return the path item of a read request on a volume: 202 with the request."""
    return {
        "post": _op(
            summary,
            "Reads",
            ok=202,
            errors=(400, 401, 403, 404, 409, 429),
            params=[LAB_ID, _path_param("volume_id")],
            request=_json(
                {"type": "object", "properties": {"path": {"type": "string"}}}, required=False
            ),
        )
    }


STACK_ID = _path_param("stack_id", description="Stack id")
PACK_ID = _path_param("pack_id", description="Pack id")
SOURCE_ID = _path_param("source_id", description="Pack source id")
PACK_SOURCE = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "url": {"type": "string", "description": "SSH or HTTPS URL of the repository"},
        "default_ref": {"type": "string", "description": "Default branch (default main)"},
        "auth": {"enum": ["https_token", "ssh_key", "none"]},
        "username": {"type": ["string", "null"]},
        "token": {
            "type": ["string", "null"],
            "description": "HTTPS token, write-only: never returned (`has_token`)",
        },
    },
    "additionalProperties": False,
}
PACK_SOURCE_SAVED = (
    "A new SSH source gets a key pair (`key_generated`): add `ssh_public_key` on the repository"
    " as a read-only deploy key, then `POST .../refresh`. Another source is read at once"
    " (`read`, or `read_error`): its packs follow the default branch. No token or private key"
    " is returned."
)
PACK_BODY = {
    "type": "object",
    "required": ["name", "stacks"],
    "properties": {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "steps": {"type": "array", "items": {"type": "object"}},
        "stacks": {"type": "array", "items": {"type": "integer"}, "description": "stack ids"},
    },
}


#: The version check of a granular topology edit (body field or ``DELETE`` query).
EXPECTED_VERSION = {
    "type": "integer",
    "description": "topology_version read; conflict when the topology changed since. Default:"
    " the version loaded at the call",
}
EXPECTED_QUERY = _query("expected_version", "integer", EXPECTED_VERSION["description"])
#: The logo of a stack (``Stack.Logo``).
STACK_LOGO = {"type": "string", "enum": ["prelude", "arolo", "netbox", "infrahub"]}

#: The body of a login change (a node or a stack instance).
LOGIN = {
    "type": "object",
    "properties": {"username": {"type": "string"}, "password": {"type": "string"}},
}
#: The settings of a host (``POST /hosts``, ``PATCH /hosts/<id>``).
HOST_SETTINGS = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "address": {"type": "string", "description": "FQDN or IP address"},
        "public_address": {"type": ["string", "null"]},
        "port_range": {"type": "string", "description": "start-end, e.g. 20000-29999"},
        "mgmt_pool": {"type": "string", "description": "e.g. 172.20.0.0/16"},
        "note": {"type": "string"},
    },
}
#: The name of a lab started by hand, in a path.
UNMANAGED = _path_param("name", "string", "Name of the lab started by hand")
#: The fields of an external network of a host.
HOST_NETWORK = {
    "type": "object",
    "properties": {
        "docker_network": {"type": "string"},
        "subnet": {"type": "string"},
        "gateway": {"type": ["string", "null"]},
        "description": {"type": "string"},
    },
}
#: The fields of a Git link (``POST`` and ``PATCH /labs/<id>/git/link``).
GIT_LINK = {
    "type": "object",
    "properties": {
        "url": {"type": "string", "description": "SSH or HTTPS URL"},
        "branch": {"type": "string", "description": "Default main"},
        "folder": {"type": "string", "description": "Default the lab name"},
        "auth": {"enum": ["ssh_key", "https_token", "none"]},
        "username": {"type": "string", "description": "HTTPS user name"},
        "token": {"type": "string", "description": "HTTPS token, write-only"},
    },
}
#: The answer of a granular edit.
EDIT_BODY = {"$ref": "#/components/schemas/TopologyEdit"}


def _paths() -> dict:
    """Return the ``paths`` object."""
    write_errors = (400, 401, 403, 404, 409, 422, 429)
    node = _path_param("node", "string", "Node name or id")
    instance = _path_param("instance", "string", "Instance name or id")
    from apps.api.openapi_admin import account_paths, template_paths  # they import the helpers
    from apps.api.openapi_images import image_paths

    edition = settings.EDITION.openapi_paths
    return {
        **(import_string(edition)() if edition else {}),
        **image_paths(),
        **account_paths(),
        **template_paths(),
        "/openapi.json": {
            "get": {
                "summary": "This document",
                "tags": ["Meta"],
                "security": [],
                "responses": _responses(errors=()),
            }
        },
        "/me": {"get": _op("The user and the token", "Meta")},
        "/settings": {
            "get": _op(
                "Server settings (administrators), as the Settings page",
                "Meta",
                body={"type": "object"},
                description="Groups of settings: name, kind (value, url, secret), origin (env,"
                " default), description, and value (a URL with its password masked) or, for a"
                " secret, only set (true or false). Read-only: the settings are changed in .env.",
            )
        },
        "/hosts": {
            "get": _op(
                "Hosts: every detail for administrators, the new lab choices for lab users",
                "Hosts",
                body={"type": "object"},
            ),
            "post": _op(
                "Register a host (administrators)",
                "Hosts",
                ok=201,
                errors=(400, 401, 403, 409, 422, 429),
                request=_json(HOST_SETTINGS),
                description=(
                    "The settings of the Add host dialog, checked the same way (422 with"
                    " `details.fields`); `port_range` and `mgmt_pool` default to 20000-29999 and"
                    " 172.20.0.0/16. The answer holds a secret, returned this once:"
                    " `enrollment.token`, in clear and inside `enrollment.install_command`."
                    " NetStudio keeps only its hash; no later read returns it. 409"
                    " `edition_limit` when the edition allows no more hosts."
                ),
            ),
        },
        "/hosts/{host_id}": {
            "get": _op(
                "One host: state, facts, settings, daemon, external networks, labs started by hand",
                "Hosts",
                params=[_path_param("host_id")],
                description=(
                    "Administrators get the detail: `status` (`pending` until the daemon"
                    " enrolls, then `online`), `last_seen_at`, the versions, `facts`,"
                    " `settings` (what PATCH takes) and `daemon` (enrolled, when, until when the"
                    " unused enrollment token works). No secret: never a token."
                ),
            ),
            "patch": _op(
                "Change the settings of a host (administrators)",
                "Hosts",
                errors=(400, 401, 403, 404, 422, 429),
                request=_json(HOST_SETTINGS),
                params=[_path_param("host_id")],
                description=(
                    "A setting left out keeps its value. Refused (422) as on the Settings tab: a"
                    " port range or a management pool that no longer holds what the labs of the"
                    " host use, a maximum below the labs deployed."
                ),
            ),
            "delete": _op(
                "Delete a host (administrators)",
                "Hosts",
                errors=(401, 403, 404, 409, 429),
                params=[_path_param("host_id")],
                description="409 `in_use` while labs are assigned to the host.",
            ),
        },
        "/hosts/{host_id}/enrollment-token": {
            "post": _op(
                "Issue a new enrollment token (administrators)",
                "Hosts",
                ok=201,
                errors=(401, 403, 404, 429),
                params=[_path_param("host_id")],
                description=(
                    "Generate a new token on a pending host, Reinstall daemon on a registered"
                    " one (the new daemon enrolls the same host). The previous token stops"
                    " working. The answer holds a secret, returned this once:"
                    " `enrollment.token`, in clear and inside `enrollment.install_command`."
                ),
            )
        },
        "/hosts/{host_id}/networks": {
            "get": _op(
                "External management networks of the host, with their state and labs"
                " (administrators)",
                "Hosts",
                params=[_path_param("host_id")],
                description="`undeclared`: the Docker networks of the last inventory not declared.",
            ),
            "post": _op(
                "Declare an external network (administrators)",
                "Hosts",
                ok=201,
                errors=(400, 401, 403, 404, 422, 429),
                request=_json(HOST_NETWORK),
                params=[_path_param("host_id")],
            ),
        },
        "/hosts/{host_id}/networks/{network_id}": {
            "patch": _op(
                "Change an external network (administrators)",
                "Hosts",
                errors=(400, 401, 403, 404, 422, 429),
                request=_json(HOST_NETWORK),
                params=[_path_param("host_id"), _path_param("network_id")],
                description=(
                    "A field left out keeps its value. While labs use the network, a new name"
                    " or subnet is refused (422)."
                ),
            ),
            "delete": _op(
                "Remove the declaration of an external network (administrators)",
                "Hosts",
                errors=(401, 403, 404, 409, 429),
                params=[_path_param("host_id"), _path_param("network_id")],
                description=(
                    "The Docker network on the host is not touched; 409 `in_use` while labs use it."
                ),
            ),
        },
        "/hosts/{host_id}/images": {
            "get": _op(
                "The image library compared with the host (administrators)",
                "Hosts",
                body=PAGE_BODY,
                params=[
                    _path_param("host_id"),
                    _query("q", "string", "Reference contains"),
                    _query("show", "string", "present or missing"),
                    *PAGE,
                ],
            ),
            "post": _op(
                "Push an image of the library to the host (administrators)",
                "Hosts",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(400, 401, 403, 404, 409, 429),
                request=_json(
                    {
                        "type": "object",
                        "required": ["image"],
                        "properties": {"image": {"type": "integer", "description": "Image id"}},
                    }
                ),
                params=[_path_param("host_id")],
                description=(
                    "409 `refused` with the reason: no archive, no daemon, not enough disk."
                ),
            ),
        },
        "/hosts/{host_id}/images/{image_id}": {
            "delete": _op(
                "Remove an image from the host; it stays in the library (administrators)",
                "Hosts",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(401, 403, 404, 409, 429),
                params=[_path_param("host_id"), _path_param("image_id")],
                description="409 `refused` while a deployed lab of the host uses it.",
            )
        },
        "/hosts/{host_id}/volumes": {
            "get": _op(
                "Volumes of the host: lab volumes and orphans (administrators)",
                "Hosts",
                params=[_path_param("host_id")],
            )
        },
        "/hosts/{host_id}/volumes/{name}": {
            "delete": _op(
                "Remove an orphan volume of the host with its data (administrators)",
                "Hosts",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(401, 403, 404, 409, 429),
                params=[_path_param("host_id"), _path_param("name", "string", "Volume name")],
            )
        },
        "/hosts/{host_id}/checks": {
            "get": _op(
                "Checks of the host, newest first (administrators)",
                "Hosts",
                body=PAGE_BODY,
                params=[_path_param("host_id"), _query("status", "string", "ok or error"), *PAGE],
            )
        },
        "/hosts/{host_id}/unmanaged": {
            "get": _op(
                "Labs started by hand on the host, grouped (administrators)",
                "Hosts",
                params=[_path_param("host_id")],
            )
        },
        "/hosts/{host_id}/unmanaged/{name}/read": {
            "post": _op(
                "Read a lab started by hand on the host: the first step of Manage",
                "Hosts",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(401, 403, 404, 409, 429),
                params=[_path_param("host_id"), UNMANAGED],
                description=(
                    "Roles that create labs. 409 `managed` when it was managed already,"
                    " `refused` when the host takes no lab."
                ),
            )
        },
        "/hosts/{host_id}/unmanaged/{name}/proposal": {
            "get": _op(
                "What Manage would create from a read",
                "Hosts",
                errors=(400, 401, 403, 404, 409, 429),
                params=[
                    _path_param("host_id"),
                    UNMANAGED,
                    _query("operation", "integer", "The read operation"),
                    _query("mgmt_network", "string", "isolated or an external network id"),
                ],
                description="409 `pending` while the daemon reads, `read_failed` with why.",
            )
        },
        "/hosts/{host_id}/unmanaged/{name}/manage": {
            "post": _op(
                "Create a draft lab from a lab started by hand",
                "Hosts",
                ok=201,
                errors=write_errors,
                params=[_path_param("host_id"), UNMANAGED],
                request=_json(
                    {
                        "type": "object",
                        "required": ["operation", "lab_name", "subnet"],
                        "properties": {
                            "operation": {"type": "integer"},
                            "lab_name": {"type": "string"},
                            "subnet": {"type": "string"},
                            "addresses": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                            },
                            "mgmt_network": {"type": "string"},
                            "restart": {"type": "boolean"},
                            "confirm_destroy": {"type": "string"},
                        },
                    }
                ),
                description=(
                    "As the Manage dialog: the lab started by hand keeps running. With"
                    " `restart` it is stopped too (containers removed, volumes kept) and the new"
                    " lab starts once it is gone; `confirm_destroy` must then be the name of the"
                    " lab started by hand (422 otherwise). Roles that create labs."
                ),
            )
        },
        "/hosts/{host_id}/revoke": {
            "post": _op(
                "Revoke the daemon of the host (administrators)",
                "Hosts",
                errors=(401, 403, 404, 409, 429),
                params=[_path_param("host_id")],
                description=(
                    "Its credential and unused enrollment token stop working at once; 409"
                    " `refused` when no daemon credential is active."
                ),
            )
        },
        "/hosts/{host_id}/maintenance": {
            "post": _op(
                "Put the host in maintenance or end it (administrators)",
                "Hosts",
                request=_json(
                    {
                        "type": "object",
                        "required": ["maintenance"],
                        "properties": {"maintenance": {"type": "boolean"}},
                    }
                ),
                params=[_path_param("host_id")],
            )
        },
        "/hosts/{host_id}/refresh": {
            "post": _op(
                "Ask the daemon of the host for a fresh report (administrators)",
                "Hosts",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(401, 403, 404, 429),
                params=[_path_param("host_id")],
            )
        },
        "/hosts/{host_id}/prune": {
            "post": _op(
                "Free disk space on the host (administrators)",
                "Hosts",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=write_errors,
                request=_json(
                    {
                        "type": "object",
                        "required": ["types"],
                        "properties": {
                            "types": {
                                "type": "array",
                                "items": {
                                    "enum": [
                                        "build_cache",
                                        "unused_images",
                                        "stopped_containers",
                                        "library_images",
                                    ]
                                },
                            }
                        },
                    }
                ),
                params=[_path_param("host_id")],
            )
        },
        "/images": {"get": _op("Image library (ready images for lab users)", "Images")},
        "/images/pull": {
            "post": _op(
                "Pull an image into the library (administrators)",
                "Images",
                ok=202,
                errors=write_errors,
                description=(
                    "Each pull is an operation: the answer gives `operation` (`operations` for"
                    " `repositories`), to follow with `GET /operations/{operation_id}`."
                ),
                request=_json(
                    {
                        "type": "object",
                        "description": "Give repository (+ tag), or reference, or repositories.",
                        "properties": {
                            "registry": {"type": ["integer", "string", "null"]},
                            "repository": {"type": "string"},
                            "tag": {"type": "string"},
                            "reference": {
                                "type": "string",
                                "description": "postgres:18-alpine: the registry that names it, "
                                "else the first declared one that has it",
                            },
                            "repositories": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "a folder: each image at its latest or newest tag",
                            },
                        },
                    }
                ),
            )
        },
        "/stacks": {
            "get": _op(
                "Stacks (administrators)",
                "Stacks",
                params=[
                    _query("q", "string", "name, description or member contains"),
                    _query("state", "string", "enabled or disabled"),
                ],
            ),
            "post": _op(
                "Create a stack from its definition text and steps (administrators)",
                "Stacks",
                ok=201,
                request=_json(
                    {
                        "type": "object",
                        "required": ["definition"],
                        "properties": {
                            "name": {"type": "string"},
                            "vendor": {"type": "string"},
                            "description": {"type": "string"},
                            "logo": STACK_LOGO,
                            "instance_name": {"type": "string"},
                            "definition": {"type": "string"},
                            "steps": {"type": "array", "items": {"type": "object"}},
                            "instance_settings": {"type": "array", "items": {"type": "object"}},
                            "api": {"type": "object"},
                        },
                    }
                ),
                errors=write_errors,
            ),
        },
        "/stacks/{stack_id}": {
            "get": _op("One stack", "Stacks", params=[STACK_ID]),
            "put": _op(
                "Change a stack: definition text, steps, settings, API, identity",
                "Stacks",
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "vendor": {"type": "string"},
                            "description": {"type": "string"},
                            "logo": STACK_LOGO,
                            "instance_name": {"type": "string"},
                            "definition": {"type": "string"},
                            "steps": {"type": "array", "items": {"type": "object"}},
                            "instance_settings": {"type": "array", "items": {"type": "object"}},
                            "api": {"type": "object"},
                        },
                    }
                ),
                errors=write_errors,
                params=[STACK_ID],
            ),
            "delete": _op(
                "Delete a stack no lab uses",
                "Stacks",
                errors=write_errors,
                params=[STACK_ID],
            ),
        },
        "/stacks/{stack_id}/enabled": {
            "put": _op(
                "Show or hide a stack in the studio palette",
                "Stacks",
                errors=write_errors,
                params=[STACK_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["enabled"],
                        "properties": {"enabled": {"type": "boolean"}},
                    }
                ),
            )
        },
        "/packs": {
            "get": _op(
                "Packs",
                "Packs",
                params=[_query("stack", "string", "slug of a stack")],
            ),
            "post": _op(
                "Create a pack",
                "Packs",
                ok=201,
                errors=write_errors,
                request=_json(PACK_BODY),
            ),
        },
        "/packs/{pack_id}": {
            "get": _op("One pack with its steps and files", "Packs", params=[PACK_ID]),
            "put": _op(
                "Change a pack that is not read from Git",
                "Packs",
                errors=write_errors,
                params=[PACK_ID],
                request=_json(PACK_BODY),
            ),
            "delete": _op(
                "Delete a pack no stack or lab applies",
                "Packs",
                errors=write_errors,
                params=[PACK_ID],
            ),
        },
        "/packs/{pack_id}/files": {
            "post": _op(
                "Add a file to a pack, or replace the one of the same name",
                "Packs",
                ok=201,
                errors=(400, 401, 403, 404, 409, 413, 422, 429),
                params=[PACK_ID],
                request={
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "content": {"type": "string", "description": "10 MB at most"},
                                    "content_base64": {"type": "string"},
                                },
                            }
                        },
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "file": {
                                        "type": "string",
                                        "contentMediaType": "application/octet-stream",
                                    },
                                },
                            }
                        },
                    },
                },
            )
        },
        "/packs/{pack_id}/files/{file_id}": {
            "get": _op(
                "The bytes of a file of a pack",
                "Packs",
                params=[PACK_ID, _path_param("file_id")],
            ),
            "delete": _op(
                "Remove a file from a pack",
                "Packs",
                errors=write_errors,
                params=[PACK_ID, _path_param("file_id")],
            ),
        },
        "/packs/{pack_id}/read-version": {
            "post": _op(
                "Read one more version of a pack that comes from Git",
                "Packs",
                errors=write_errors,
                params=[PACK_ID],
                request=_json(
                    {"type": "object", "properties": {"ref": {"type": "string"}}}, required=False
                ),
            )
        },
        "/packs/{pack_id}/move-to-git": {
            "post": _op(
                "Attach a pack that has no source to a folder of a Git source",
                "Packs",
                errors=write_errors,
                params=[PACK_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["source"],
                        "properties": {
                            "source": {"type": "integer"},
                            "folder": {"type": "string"},
                        },
                    }
                ),
            )
        },
        "/pack-sources": {
            "get": _op("Git sources of packs (no credential)", "Packs"),
            "post": _op(
                "Add a Git source of packs",
                "Packs",
                ok=201,
                errors=write_errors,
                request=_json({**PACK_SOURCE, "required": ["name", "url"]}),
                description=PACK_SOURCE_SAVED,
            ),
        },
        "/pack-sources/{source_id}": {
            "get": _op("One Git source of packs (no credential)", "Packs", params=[SOURCE_ID]),
            "patch": _op(
                "Change a Git source of packs",
                "Packs",
                errors=write_errors,
                request=_json(PACK_SOURCE),
                params=[SOURCE_ID],
                description="A field left out keeps its value; the token is kept unless the URL"
                " changes. " + PACK_SOURCE_SAVED,
            ),
            "delete": _op(
                "Delete a source no pack is read from",
                "Packs",
                errors=write_errors,
                params=[SOURCE_ID],
            ),
        },
        "/pack-sources/{source_id}/refresh": {
            "post": _op(
                "Read the branches and tags of the repository again",
                "Packs",
                errors=write_errors,
                params=[SOURCE_ID],
            )
        },
        "/pack-sources/{source_id}/folders": {
            "get": _op(
                "Folders with a pack.json that are not a pack yet",
                "Packs",
                errors=write_errors,
                params=[SOURCE_ID, _query("ref", "string", "branch, tag or commit")],
            )
        },
        "/pack-sources/{source_id}/packs": {
            "post": _op(
                "Add a folder of a source as a pack",
                "Packs",
                ok=201,
                errors=write_errors,
                params=[SOURCE_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["folder"],
                        "properties": {"folder": {"type": "string"}, "ref": {"type": "string"}},
                    }
                ),
            )
        },
        "/labs": {
            "get": _op(
                "Labs the user can read",
                "Labs",
                body=PAGE_BODY,
                params=[
                    *PAGE,
                    _query("scope", "string", "all, mine or shared"),
                    _query("q", "string", "Name contains"),
                    _query("host", "integer", "Host id"),
                    _query("state", "string", "Lab state"),
                    _query("owner", "integer", "Owner user id"),
                    _query("team", "integer", "Shared with this team id"),
                    _query("tag", "string", "Tag"),
                ],
            ),
            "post": _op(
                "Create a draft lab",
                "Labs",
                ok=201,
                errors=write_errors,
                request=_json({"$ref": "#/components/schemas/LabCreate"}),
            ),
        },
        "/labs/import": {
            "post": _op(
                "Import a .clab.yml (text or zip) as a new draft lab",
                "Labs",
                ok=201,
                errors=(400, 401, 403, 413, 422, 429),
                request={
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "text": {
                                        "type": "string",
                                        "description": ".clab.yml text, 1 MB at most",
                                    },
                                    "zip_base64": {
                                        "type": "string",
                                        "description": "zip, 50 MB at most (the body: 70 MB)",
                                    },
                                    "name": {"type": "string"},
                                    "host": {"type": ["integer", "string"]},
                                    "mgmt_network": {"type": ["integer", "string"]},
                                    "replace": {
                                        "type": "integer",
                                        "description": "a lab to import into instead"
                                        " (as POST /labs/{lab_id}/import)",
                                    },
                                    "dry_run": {
                                        "type": "boolean",
                                        "description": "with replace: what the file changes",
                                    },
                                },
                            }
                        },
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "file": {
                                        "type": "string",
                                        "contentMediaType": "application/octet-stream",
                                    },
                                    "name": {"type": "string"},
                                    "host": {"type": "string"},
                                    "mgmt_network": {"type": "string"},
                                },
                            }
                        },
                    },
                },
            )
        },
        "/labs/{lab_id}/import": {
            "post": _op(
                "Import a .clab.yml (text or zip) into the lab, as the Import of its menu: a"
                " draft or stopped lab takes any file, a running one only port forward and"
                " configuration changes; dry_run answers what the file changes",
                "Labs",
                errors=(400, 401, 403, 404, 409, 413, 422, 429),
                params=[LAB_ID],
                request={
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "text": {"type": "string"},
                                    "zip_base64": {"type": "string"},
                                    "dry_run": {"type": "boolean"},
                                },
                            }
                        },
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "file": {
                                        "type": "string",
                                        "contentMediaType": "application/octet-stream",
                                    },
                                    "dry_run": {"type": "string"},
                                },
                            }
                        },
                    },
                },
            )
        },
        "/labs/{lab_id}": {
            "get": _op(
                "One lab with its nodes, links and the operation in progress",
                "Labs",
                params=[LAB_ID],
            ),
            "patch": _op(
                "Change the settings of a lab (write access)",
                "Labs",
                errors=write_errors,
                params=[LAB_ID],
                request=_json({"$ref": "#/components/schemas/LabPatch"}),
            ),
            "delete": _op(
                "Delete a stopped or draft lab (admin access)",
                "Labs",
                errors=(401, 403, 404, 409, 429),
                params=[
                    LAB_ID,
                    _query(
                        "forget",
                        "boolean",
                        "1: delete it now without its host, which is not online",
                    ),
                ],
            ),
        },
        "/labs/{lab_id}/duplicate": {
            "post": _op(
                "Duplicate a lab",
                "Labs",
                ok=201,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "host": {"type": ["integer", "string"]},
                        },
                    },
                    required=False,
                ),
            )
        },
        "/labs/{lab_id}/export": {
            "get": {
                "summary": "Export zip: .clab.yml and startup configurations",
                "tags": ["Labs"],
                "parameters": [LAB_ID],
                "responses": {
                    "200": {
                        "description": "The zip",
                        "content": {
                            "application/zip": {
                                "schema": {"type": "string", "contentMediaType": "application/zip"}
                            }
                        },
                    },
                    **_responses(errors=(401, 404, 429)),
                },
            }
        },
        "/labs/{lab_id}/clab.yml": {
            "get": {
                "summary": "The generated .clab.yml",
                "tags": ["Labs"],
                "parameters": [LAB_ID],
                "responses": {
                    "200": {
                        "description": "The file",
                        "content": {"application/yaml": {"schema": {"type": "string"}}},
                    },
                    **_responses(errors=(401, 404, 429)),
                },
            }
        },
        "/labs/{lab_id}/ssh-config": {
            "get": {
                "summary": "The SSH client file of the lab (Host <node>-<lab> per SSH or NETCONF"
                " forward)",
                "tags": ["Labs"],
                "parameters": [LAB_ID],
                "responses": {
                    "200": {
                        "description": "The file: one Host block per forward of node port 22"
                        " or 830 (<node>-<lab>-netconf), User from the node login, never a"
                        " password",
                        "content": {"text/plain": {"schema": {"type": "string"}}},
                    },
                    **_responses(errors=(401, 404, 429)),
                },
            }
        },
        "/ssh-config": {
            "get": {
                "summary": "The SSH client file of every lab the caller can read",
                "tags": ["Labs"],
                "responses": {
                    "200": {
                        "description": "The file, as for /labs/{lab_id}/ssh-config, every lab"
                        " (stopped ones too)",
                        "content": {"text/plain": {"schema": {"type": "string"}}},
                    },
                    **_responses(errors=(401, 429)),
                },
            }
        },
        "/labs/{lab_id}/topology": {
            "get": _op(
                "The stored topology in the studio payload format",
                "Topology",
                body={"$ref": "#/components/schemas/Topology"},
                params=[LAB_ID],
            ),
            "put": _op(
                "Save a topology payload, checked against expected_version (stack instances"
                " included, under the rules of the studio)",
                "Topology",
                errors=write_errors,
                params=[LAB_ID],
                request=_json({"$ref": "#/components/schemas/Topology"}),
            ),
        },
        "/labs/{lab_id}/nodes": {
            "post": _op(
                "Add a node of a template with its defaults (name: r1, fw1, app1... by default)",
                "Topology",
                ok=201,
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["template"],
                        "properties": {
                            "template": {"type": "string", "description": "Template slug"},
                            "name": {"type": "string"},
                            "image": {"type": "string"},
                            "cpu": {"type": "number"},
                            "memory_mb": {"type": "integer"},
                            "env": {"type": "object"},
                            "mgmt_mode": {"enum": ["auto", "fixed"]},
                            "mgmt_ipv4": {"type": ["string", "null"]},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "expected_version": EXPECTED_VERSION,
                        },
                    }
                ),
            )
        },
        "/labs/{lab_id}/nodes/{node}": {
            "patch": _op(
                "Change fields of a node (the fields of the MCP tool set_node)",
                "Topology",
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID, node],
                request=_json(
                    {
                        "type": "object",
                        "required": ["fields"],
                        "properties": {
                            "fields": {"type": "object"},
                            "expected_version": EXPECTED_VERSION,
                        },
                    }
                ),
            ),
            "delete": _op(
                "Remove a node with its links, port forwards and volumes",
                "Topology",
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID, node, EXPECTED_QUERY],
            ),
        },
        "/labs/{lab_id}/links": {
            "post": _op(
                "Link two nodes (each interface: the first free one by default)",
                "Topology",
                ok=201,
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["a_node", "b_node"],
                        "properties": {
                            "a_node": {"type": "string"},
                            "b_node": {"type": "string"},
                            "a_interface": {"type": "string"},
                            "b_interface": {"type": "string"},
                            "mtu": {"type": ["integer", "null"]},
                            "label": {"type": "string"},
                            "expected_version": EXPECTED_VERSION,
                        },
                    }
                ),
            ),
            "delete": _op(
                "Remove the link between two nodes (interfaces when several join them)",
                "Topology",
                body=EDIT_BODY,
                errors=write_errors,
                params=[
                    LAB_ID,
                    _query("a_node", "string", "Node name or id"),
                    _query("b_node", "string", "Node name or id"),
                    _query("a_interface", "string", "Interface of a_node"),
                    _query("b_interface", "string", "Interface of b_node"),
                    EXPECTED_QUERY,
                ],
            ),
        },
        "/labs/{lab_id}/links/{link}": {
            "delete": _op(
                "Remove a link by its id",
                "Topology",
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID, _path_param("link", description="Link id"), EXPECTED_QUERY],
            )
        },
        "/labs/{lab_id}/validate": {
            "post": _op(
                "Validate a payload (or the stored topology without a body)",
                "Topology",
                params=[LAB_ID],
                body={"$ref": "#/components/schemas/Validation"},
                request=_json({"$ref": "#/components/schemas/Topology"}, required=False),
            )
        },
        "/labs/{lab_id}/start": _lab_action("Start the lab"),
        "/labs/{lab_id}/stop": _lab_action(
            "Stop the lab (containers removed) or pause it (containers kept)"
        ),
        "/labs/{lab_id}/pause": _lab_action("Pause the lab"),
        "/labs/{lab_id}/resume": _lab_action("Resume a paused lab"),
        "/labs/{lab_id}/apply": _lab_action("Apply the pending port forward changes now"),
        "/labs/{lab_id}/force-stop": _lab_action("Force stop: stopped at once, host cleaned later"),
        "/labs/{lab_id}/refresh": _lab_action("Ask the host daemon for its inventory now"),
        "/labs/{lab_id}/continue": _lab_answer(
            "Go on without the configurations whose extraction failed (an operation in"
            " waiting_user: stop, pause or apply)",
            ok=202,
        ),
        "/labs/{lab_id}/cancel": _lab_answer(
            "Cancel the operation waiting after a failed extraction: nothing is stopped",
            ok=200,
        ),
        "/labs/{lab_id}/nodes/{node}/restart": _node_action(
            "Restart one node",
            {
                "restart_peers": {
                    "type": "array",
                    "items": {"type": ["string", "integer"]},
                    "description": "linked nodes that restart with it",
                }
            },
        ),
        "/labs/{lab_id}/nodes/{node}/stop": _node_action(
            "Stop one running node",
            {"extract_configs": {"type": "boolean", "description": "save its configuration first"}},
        ),
        "/labs/{lab_id}/nodes/{node}/start": _node_action(
            "Start one node stopped from NetStudio", {}
        ),
        "/labs/{lab_id}/exec": {
            "post": _op(
                "Run commands on nodes (routers in their CLI, apps in a shell); outputs come"
                " with the operation once it ended",
                "Lifecycle",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                request=_json(
                    {
                        "type": "object",
                        "required": ["nodes", "commands"],
                        "properties": {
                            "nodes": {"type": "array", "items": {"type": ["string", "integer"]}},
                            "commands": {
                                "oneOf": [
                                    {"type": "array", "items": {"type": "string"}},
                                    {"type": "string"},
                                ]
                            },
                            "timeout": {"type": "integer", "enum": [30, 60, 120, 300]},
                        },
                    }
                ),
                errors=(400, 401, 403, 404, 409, 429),
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/nodes/{node}/login": {
            "put": _op(
                "Change the login NetStudio signs in to a node with, in any lab state (empty"
                " username: the template login); the password is never returned",
                "Access",
                errors=write_errors,
                params=[LAB_ID, node],
                request=_json(LOGIN),
            )
        },
        "/labs/{lab_id}/instances/{instance}/login": {
            "put": _op(
                "Change the login shown for a stack instance, in any lab state (empty"
                " username: the login of the stack); the password is never returned",
                "Instances",
                errors=write_errors,
                params=[LAB_ID, instance],
                request=_json(LOGIN),
            )
        },
        "/labs/{lab_id}/node-actions": {
            "post": _op(
                "Start, stop, restart, extract or run a command on several nodes at once, as the"
                " bar of the Nodes tab: one operation",
                "Lifecycle",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                request=_json(
                    {
                        "type": "object",
                        "required": ["action", "nodes"],
                        "properties": {
                            "action": {"enum": ["start", "stop", "restart", "extract", "run"]},
                            "nodes": {"type": "array", "items": {"type": ["string", "integer"]}},
                            "extract_configs": {
                                "type": "boolean",
                                "description": "stop: save their configurations first",
                            },
                            "comment": {"type": "string", "description": "extract"},
                            "commands": {
                                "oneOf": [
                                    {"type": "array", "items": {"type": "string"}},
                                    {"type": "string"},
                                ],
                                "description": "run",
                            },
                            "timeout": {"type": "integer", "enum": [30, 60, 120, 300]},
                        },
                    }
                ),
                errors=(400, 401, 403, 404, 409, 429),
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/metrics": {
            "get": _op(
                "CPU and memory of the nodes over a range, summed and per node",
                "Labs",
                errors=(400, 401, 404, 429),
                params=[
                    LAB_ID,
                    _query("range", "string", "1h (default), 24h, 7d or custom"),
                    _query("from", "string", "custom: start, ISO 8601"),
                    _query("to", "string", "custom: end, ISO 8601"),
                ],
            )
        },
        "/labs/{lab_id}/state": {
            "get": _op(
                "Live state: lab state, nodes with runtime state and address",
                "Lifecycle",
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/access": {
            "get": _op(
                "Access: port forwards with host:port and command, node logins",
                "Access",
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/forwards": {
            "get": _op("Port forward rules", "Access", params=[LAB_ID]),
            "post": _op(
                "Add a port forward rule",
                "Access",
                ok=201,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["node", "node_port"],
                        "properties": {
                            "node": {"type": ["string", "integer"]},
                            "node_port": {"type": "integer"},
                            "protocol": {"enum": ["tcp", "udp"]},
                            "host_port": {"type": ["integer", "null"]},
                            "description": {"type": "string"},
                            "web": {
                                "enum": ["", "none", "http", "https"],
                                "description": "Web app of the lab gateway; empty or absent:"
                                " from the template",
                            },
                        },
                    }
                ),
            ),
        },
        "/labs/{lab_id}/forwards/discard": {
            "post": _op(
                "Discard every pending port forward change",
                "Access",
                errors=write_errors,
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/forwards/{forward_id}/discard": {
            "post": _op(
                "Discard the pending change of one rule (back as deployed)",
                "Access",
                errors=write_errors,
                params=[LAB_ID, _path_param("forward_id")],
            )
        },
        "/labs/{lab_id}/forwards/{forward_id}": {
            "patch": _op(
                "Say whether the rule is a web app of the lab gateway (at once)",
                "Access",
                errors=write_errors,
                params=[LAB_ID, _path_param("forward_id")],
                request=_json(
                    {
                        "type": "object",
                        "required": ["web"],
                        "properties": {"web": {"enum": ["none", "http", "https"]}},
                    }
                ),
            ),
            "delete": _op(
                "Remove a port forward rule (pending on a deployed lab)",
                "Access",
                errors=(401, 403, 404, 409, 429),
                params=[LAB_ID, _path_param("forward_id")],
            ),
        },
        "/labs/{lab_id}/configs": {
            "get": _op(
                "Saved configuration versions of each router and firewall",
                "Configurations",
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/nodes/{node}/configs": {
            "post": _op(
                "Upload a configuration as the next version of a node",
                "Configurations",
                ok=201,
                errors=(400, 401, 403, 404, 413, 422, 429),
                params=[LAB_ID, node],
                request={
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "content": {"type": "string", "description": "10 MB at most"},
                                    "comment": {"type": "string"},
                                },
                            }
                        },
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "file": {
                                        "type": "string",
                                        "contentMediaType": "application/octet-stream",
                                    },
                                    "comment": {"type": "string"},
                                },
                            }
                        },
                    },
                },
            )
        },
        "/labs/{lab_id}/nodes/{node}/configs/diff": {
            "get": _op(
                "Unified diff of two saved versions of a node",
                "Configurations",
                errors=(400, 401, 404, 429),
                params=[
                    LAB_ID,
                    node,
                    _query("old", "string", "Version number; default: the one before new"),
                    _query("new", "string", "Version number or latest (default)"),
                ],
            )
        },
        "/labs/{lab_id}/nodes/{node}/configs/{version}": {
            "get": _op(
                "One saved version with its text",
                "Configurations",
                params=[LAB_ID, node, _path_param("version", "string", "Version number or latest")],
            ),
            "delete": _op(
                "Delete a saved version and its file",
                "Configurations",
                errors=write_errors,
                params=[LAB_ID, node, _path_param("version", "string", "Version number or latest")],
            ),
        },
        "/labs/{lab_id}/nodes/{node}/configs/{version}/pin": {
            "post": _op(
                "Pin a saved version (never deleted by the retention) or unpin it",
                "Configurations",
                errors=write_errors,
                params=[LAB_ID, node, _path_param("version", "string", "Version number or latest")],
                request=_json(
                    {"type": "object", "properties": {"pinned": {"type": "boolean"}}},
                    required=False,
                ),
            )
        },
        "/labs/{lab_id}/nodes/{node}/configs/{version}/ascii-copy": {
            "post": _op(
                "Save the ASCII transliteration of a version as the next version",
                "Configurations",
                errors=write_errors,
                params=[LAB_ID, node, _path_param("version", "string", "Version number or latest")],
            )
        },
        "/labs/{lab_id}/nodes/{node}/startup": {
            "put": _op(
                "Choose what a node boots with at the next start",
                "Configurations",
                errors=write_errors,
                params=[LAB_ID, node],
                request=_json(
                    {
                        "type": "object",
                        "required": ["startup"],
                        "properties": {
                            "startup": {
                                "type": ["string", "integer"],
                                "description": "latest, template or a version number",
                            }
                        },
                    }
                ),
            )
        },
        "/labs/{lab_id}/configs/zip": {
            "get": {
                "summary": "Zip of the latest saved version of every node",
                "tags": ["Configurations"],
                "parameters": [LAB_ID],
                "responses": {
                    **_responses(errors=(401, 404, 429)),
                    "200": {
                        "description": "The zip",
                        "content": {
                            "application/zip": {
                                "schema": {"type": "string", "contentMediaType": "application/zip"}
                            }
                        },
                    },
                },
            }
        },
        "/labs/{lab_id}/configs/reset": {
            "post": _op(
                "Every node boots with its template default at the next start",
                "Configurations",
                errors=write_errors,
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/extract": {
            "post": _op(
                "Extract configurations now (every node, or one)",
                "Configurations",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "node": {"type": ["string", "integer"]},
                            "comment": {"type": "string"},
                        },
                    },
                    required=False,
                ),
            )
        },
        "/labs/{lab_id}/git": {
            "get": _op(
                "Git status of the linked repository",
                "Git",
                params=[LAB_ID, _query("fetch", "string", "1: fetch when stale")],
            )
        },
        "/labs/{lab_id}/git/link": {
            "get": _op(
                "The Git link of the lab, as its Settings panel (read access)",
                "Git",
                params=[LAB_ID],
                description=(
                    "URL (without user info), branch, folder, auth, username, the public SSH"
                    " key to add as a deploy key, the fingerprints of the server key and of a"
                    " new one waiting (`host_key_pending`), the connection state. No secret:"
                    " never the HTTPS token (`has_token` says one is stored) nor the private"
                    ' key. `{"linked": false}` without a link.'
                ),
            ),
            "post": _op(
                "Link a repository (write access)",
                "Git",
                ok=201,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(GIT_LINK),
                description=(
                    "The checks of the Settings panel (422 with `details.fields`); 409 `linked`"
                    " when the lab has a link. `token` is write-only: taken, never returned."
                    " With `ssh_key` NetStudio generates the key pair and returns its public"
                    " key; the private key never leaves NetStudio."
                ),
            ),
            "patch": _op(
                "Change the link (write access)",
                "Git",
                errors=write_errors,
                params=[LAB_ID],
                request=_json(GIT_LINK),
                description=(
                    "A field left out keeps its value; a stored token is kept while the URL"
                    " does not change. A new URL, branch or folder drops the Git state (the"
                    " saved configurations stay). 409 `not_linked`, `busy`."
                ),
            ),
            "delete": _op(
                "Unlink the repository (write access)",
                "Git",
                errors=(401, 403, 404, 409, 429),
                params=[LAB_ID],
                description="The saved configurations and the repository stay.",
            ),
        },
        "/labs/{lab_id}/git/test": {
            "post": _op(
                "Test the connection: server, branch, write access (write access)",
                "Git",
                errors=(401, 403, 404, 409, 429),
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/git/key": {
            "post": _op(
                "Replace the SSH key pair of the lab (write access)",
                "Git",
                errors=(401, 403, 404, 409, 429),
                params=[LAB_ID],
                description=(
                    "Returns the link with the new public key; the previous deploy key stops"
                    " working. 409 `refused` when the link does not use an SSH key."
                ),
            )
        },
        "/labs/{lab_id}/git/host-key/accept": {
            "post": _op(
                "Accept the new key of the Git server (write access)",
                "Git",
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["fingerprint"],
                        "properties": {"fingerprint": {"type": "string"}},
                    }
                ),
                description=(
                    "`fingerprint` is the one of `host_key_pending` read from the link: a key"
                    " that changed again since is refused (409 `fingerprint_mismatch`). 409"
                    " `refused` when no new key waits."
                ),
            )
        },
        "/labs/{lab_id}/git/commit": {
            "post": _op(
                "Commit saved configurations",
                "Git",
                ok=202,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "nodes": {"type": "array", "items": {"type": "string"}},
                            "versions": {
                                "type": "object",
                                "additionalProperties": {"type": "integer"},
                            },
                            "message": {"type": "string"},
                            "push": {"type": "boolean"},
                        },
                    },
                    required=False,
                ),
            )
        },
        "/labs/{lab_id}/git/push": {
            "post": _op(
                "Push the commits waiting in NetStudio",
                "Git",
                ok=202,
                errors=write_errors,
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/git/pull": {
            "post": _op(
                "Pull the configurations changed in the repository",
                "Git",
                ok=202,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "resolutions": {
                                "type": "object",
                                "additionalProperties": {"enum": ["netstudio", "repository"]},
                            }
                        },
                    },
                    required=False,
                ),
            )
        },
        "/labs/{lab_id}/instances": {
            "get": _op(
                "Stack instances with their provisioning state", "Instances", params=[LAB_ID]
            ),
            "post": _op(
                "Drop an instance of an enabled stack in the topology, as the studio does",
                "Instances",
                ok=201,
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["stack"],
                        "properties": {
                            "stack": {"type": "string", "description": "Stack slug or id"},
                            "name": {"type": "string"},
                            "expected_version": EXPECTED_VERSION,
                        },
                    }
                ),
            ),
        },
        "/labs/{lab_id}/instances/{instance}": {
            "get": _op("One stack instance (name or id)", "Instances", params=[LAB_ID, instance]),
            "delete": _op(
                "Remove a stack instance from the topology with its members",
                "Instances",
                body=EDIT_BODY,
                errors=write_errors,
                params=[LAB_ID, instance, EXPECTED_QUERY],
            ),
        },
        "/labs/{lab_id}/instances/{instance}/provision": _instance_post(
            "Provision the tool now", queued=True
        ),
        "/labs/{lab_id}/instances/{instance}/reset": _instance_post(
            "Back to the start state of the tool: members recreated, volumes empty", queued=True
        ),
        "/labs/{lab_id}/instances/{instance}/forget": _instance_post(
            "Forget the values the steps kept (a token), without a reset: {forgotten: [names]}"
        ),
        "/labs/{lab_id}/instances/{instance}/settings": _instance_put(
            "Keep the values of the settings the stack declares",
            {"values": {"type": "object", "additionalProperties": {"type": "string"}}},
        ),
        "/labs/{lab_id}/packs": {
            "get": _op(
                "Packs of the lab: version and the instances each reaches", "Packs", params=[LAB_ID]
            ),
            "put": _op(
                "Choose the packs of the lab, in the order they run",
                "Packs",
                errors=(400, 401, 403, 404, 409, 422, 429),
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "properties": {"packs": {"type": "array", "items": {"type": "integer"}}},
                    }
                ),
            ),
        },
        "/labs/{lab_id}/packs/apply": {
            "post": _op(
                "Apply the packs: provision each instance a pack reaches, one after the other",
                "Packs",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(400, 401, 403, 404, 409, 429),
                params=[LAB_ID],
            )
        },
        "/labs/{lab_id}/packs/{pack_id}/add": _lab_pack_post("Add a pack to the lab"),
        "/labs/{lab_id}/packs/{pack_id}/remove": _lab_pack_post("Take a pack off the lab"),
        "/labs/{lab_id}/packs/{pack_id}/up": _lab_pack_post("Run a pack one place earlier"),
        "/labs/{lab_id}/packs/{pack_id}/down": _lab_pack_post("Run a pack one place later"),
        "/labs/{lab_id}/packs/{pack_id}/include": _lab_pack_post(
            "An instance receives the pack again (instance: name or id)",
            properties={"instance": {"type": "string"}},
        ),
        "/labs/{lab_id}/packs/{pack_id}/exclude": _lab_pack_post(
            "Leave an instance out of the pack (instance: name or id)",
            properties={"instance": {"type": "string"}},
        ),
        "/labs/{lab_id}/packs/{pack_id}/pin": _lab_pack_post(
            "Pin a pack at a version (ref: branch, tag or commit; empty: default branch)",
            properties={"ref": {"type": "string"}},
        ),
        "/labs/{lab_id}/packs/{pack_id}/update": _lab_pack_post(
            "Read the branch a pinned pack follows again"
        ),
        "/labs/{lab_id}/packs/{pack_id}/refs": {
            "post": _op(
                "Read the branches and tags of the repository of a pack again",
                "Packs",
                errors=write_errors,
                params=[LAB_ID, _path_param("pack_id")],
            )
        },
        "/labs/{lab_id}/nodes/{node}/logs": {
            "post": _op(
                "Ask for the log of a node's container (follow it with reads)",
                "Reads",
                ok=202,
                errors=write_errors,
                params=[LAB_ID, node],
                request=_json(
                    {"type": "object", "properties": {"lines": {"type": "integer"}}},
                    required=False,
                ),
            )
        },
        "/labs/{lab_id}/volumes/{volume_id}/clear": {
            "post": _op(
                "Delete the data of a volume of a stopped or draft lab",
                "Lifecycle",
                ok=202,
                body={"$ref": "#/components/schemas/Queued"},
                errors=(401, 403, 404, 409, 429),
                params=[LAB_ID, _path_param("volume_id")],
            )
        },
        "/labs/{lab_id}/volumes/{volume_id}/list": _volume_post("Ask for a folder of a volume"),
        "/labs/{lab_id}/volumes/{volume_id}/read": _volume_post(
            "Ask for a file of a volume (1 MB at most)"
        ),
        "/labs/{lab_id}/reads/{operation_id}": {
            "get": _op(
                "Where a read request stands: pending, done or failed, with its data",
                "Reads",
                errors=(400, 401, 403, 404, 429),
                params=[
                    LAB_ID,
                    _path_param("operation_id"),
                    _query("kind", "string", "logs or volume"),
                    _query("wait", "number", "seconds to wait for it to end (20 at most)"),
                ],
            )
        },
        "/labs/{lab_id}/reads/{operation_id}/download": {
            "get": _op(
                "The file of a finished read, once",
                "Reads",
                errors=(401, 403, 404, 429),
                params=[LAB_ID, _path_param("operation_id")],
            )
        },
        "/labs/{lab_id}/operations": {
            "get": _op(
                "Activity of the lab, newest first",
                "Operations",
                body=PAGE_BODY,
                params=[LAB_ID, *PAGE],
            )
        },
        "/labs/{lab_id}/shares": {
            "get": _op("Who opens the lab", "Shares", params=[LAB_ID]),
            "put": _op(
                "Replace the shares (admin access on the lab)",
                "Shares",
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "properties": {
                            "everyone_access": {"enum": [None, "read", "write", "admin"]},
                            "shares": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["target", "access"],
                                    "properties": {
                                        "target": {
                                            "type": "string",
                                            "pattern": "^(user|team):[0-9]+$",
                                        },
                                        "access": {"enum": ["read", "write", "admin"]},
                                    },
                                },
                            },
                        },
                    }
                ),
            ),
            "post": _op(
                "Share the lab with a user or a team (admin access on the lab)",
                "Shares",
                ok=201,
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["target", "access"],
                        "properties": {
                            "target": {"type": "string", "pattern": "^(user|team):[0-9]+$"},
                            "access": {"enum": ["read", "write", "admin"]},
                        },
                    }
                ),
            ),
        },
        "/labs/{lab_id}/shares/everyone": {
            "put": _op(
                "Open the lab to everyone at a level, or to the listed users and teams only"
                " (null), admin access on the lab",
                "Shares",
                errors=write_errors,
                params=[LAB_ID],
                request=_json(
                    {
                        "type": "object",
                        "required": ["everyone_access"],
                        "properties": {
                            "everyone_access": {"enum": [None, "read", "write", "admin"]}
                        },
                    }
                ),
            )
        },
        "/labs/{lab_id}/shares/{share_id}": {
            "patch": _op(
                "Change the access of one share (admin access on the lab)",
                "Shares",
                errors=write_errors,
                params=[LAB_ID, _path_param("share_id", description="Share id")],
                request=_json(
                    {
                        "type": "object",
                        "required": ["access"],
                        "properties": {"access": {"enum": ["read", "write", "admin"]}},
                    }
                ),
            ),
            "delete": _op(
                "Remove one share (admin access on the lab)",
                "Shares",
                errors=write_errors,
                params=[LAB_ID, _path_param("share_id", description="Share id")],
            ),
        },
        "/operations": {
            "get": _op(
                "Operations on every lab, host and image, newest first (administrators)",
                "Operations",
                body=PAGE_BODY,
                params=[
                    *PAGE,
                    _query("q", "string", "Lab, host, image, user or summary contains"),
                    _query("target", "string", "lab, host or image"),
                    _query("kind", "string", "Operation kind"),
                    _query("result", "string", "success, failed, running or cancelled"),
                    _query("user", "string", "A user id, or system"),
                    _query("period", "string", "7 (default), 30 or all"),
                ],
            )
        },
        "/operations/{operation_id}": {
            "get": _op(
                "One operation: state, steps and log lines",
                "Operations",
                body={"$ref": "#/components/schemas/Operation"},
                params=[
                    _path_param("operation_id"),
                    _query("log_lines", "integer", "Last log lines, up to 2000"),
                ],
            )
        },
    }


def _schemas() -> dict:
    """Return the reusable schemas."""
    operation = {
        "type": "object",
        "required": ["id", "kind", "status", "active"],
        "properties": {
            "id": {"type": "integer"},
            "kind": {"type": "string"},
            "title": {"type": "string"},
            "status": {
                "enum": ["queued", "running", "waiting_user", "succeeded", "failed", "cancelled"]
            },
            "active": {"type": "boolean"},
            "user": {"type": "string"},
            "api_token": {"type": ["string", "null"]},
            "summary": {"type": "string"},
            "steps": {"type": "array", "items": OBJECT},
            "log": {"type": "array", "items": OBJECT},
            "outputs": {
                "type": "array",
                "items": OBJECT,
                "description": "a finished Run command, for the user who ran it with write access:"
                " node, ok, output, error, seconds",
            },
        },
    }
    issue = {
        "type": "object",
        "properties": {
            "target": {"type": "string"},
            "field": {"type": ["string", "null"]},
            "code": {"type": "string"},
            "message": {"type": "string"},
            "blocks_start": {
                "type": "boolean",
                "description": "the start refuses the lab: every error, and the warnings of"
                " an image the start cannot send (image_not_sendable)",
            },
        },
    }
    return {
        "Error": {
            "type": "object",
            "required": ["error"],
            "properties": {
                "error": {
                    "type": "object",
                    "required": ["code", "message"],
                    "properties": {
                        "code": {"type": "string"},
                        "message": {"type": "string"},
                        "details": {},
                    },
                }
            },
        },
        "Page": {
            "type": "object",
            "required": ["count", "page", "page_size", "results"],
            "properties": {
                "count": {"type": "integer"},
                "page": {"type": "integer"},
                "page_size": {"type": "integer"},
                "pages": {"type": "integer"},
                "results": {"type": "array", "items": OBJECT},
            },
        },
        "Operation": operation,
        "Queued": {
            "type": "object",
            "required": ["operation"],
            "properties": {"operation": {"$ref": "#/components/schemas/Operation"}},
        },
        "Validation": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "errors": {"type": "array", "items": issue},
                "warnings": {"type": "array", "items": issue},
                "summary": {
                    "type": "object",
                    "description": "errors, warnings, blocking (warnings that can refuse the"
                    " start), verdict {kind, check, title, text}, counts {router, firewall, app,"
                    " links}, memory {estimate_mb, free_mb, percent}, pending_forwards",
                },
            },
        },
        "TopologyEdit": {
            "type": "object",
            "description": "The answer of a granular topology edit: what changed, the new"
            " version, the row id of each new element, and the validation issues of the saved"
            " topology.",
            "properties": {
                "changed": {"type": "string"},
                "topology_version": {"type": "integer"},
                "ids": {"type": "object", "additionalProperties": {"type": "integer"}},
                "errors": {"type": "array", "items": issue},
                "warnings": {"type": "array", "items": issue},
            },
        },
        "Topology": {
            "type": "object",
            "description": "The studio payload: nodes, links, layout and"
            " expected_version. New elements take client ids starting with new-.",
            "properties": {
                "expected_version": {"type": ["integer", "null"]},
                "lab": OBJECT,
                "nodes": {"type": "array", "items": {"$ref": "#/components/schemas/TopologyNode"}},
                "links": {"type": "array", "items": {"$ref": "#/components/schemas/TopologyLink"}},
                "layout": OBJECT,
            },
        },
        "TopologyNode": {
            "type": "object",
            "description": "A node of the payload, as ``GET`` returns it; only the fields with"
            " a rule of their own are listed here. The fields the studio types as text take the"
            " typed value or the text: a value that cannot be read is a blocking error on its"
            " field (422 on save), never a 400.",
            "properties": {
                "cpu": {"type": ["number", "string"], "description": "vCPU; text: 1.5 or 1,5"},
                "memory_mb": {
                    "type": ["integer", "string"],
                    "description": "MB; text: a whole number of MB",
                },
                "env": {
                    "type": ["object", "string"],
                    "additionalProperties": {"type": "string"},
                    "description": "Names to values, or KEY=value lines",
                },
                "exec": {
                    "type": ["array", "string"],
                    "items": {"type": "string"},
                    "description": "Commands, or one command per line",
                },
                "stages": {
                    "type": ["object", "string"],
                    "description": "{stage: {wait-for: [{node, stage}]}}, or lines"
                    " node:stage / <own stage>: node:stage",
                },
                "startup_delay": {
                    "type": ["integer", "string", "null"],
                    "description": "Seconds; blank text: 0",
                },
                "advanced": {
                    "type": ["object", "string"],
                    "description": "containerlab keys, or their YAML/JSON text",
                },
                "forwards": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "node_port": {
                                "type": ["integer", "string"],
                                "description": "A whole number, or its text",
                            }
                        },
                    },
                },
            },
        },
        "TopologyLink": {
            "type": "object",
            "description": "A link of the payload.",
            "properties": {
                "mtu": {
                    "type": ["integer", "string", "null"],
                    "description": "Bytes; null or blank text: the default",
                },
            },
        },
        "LabCreate": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "host": {
                    "type": ["integer", "string"],
                    "description": "Host id or name; auto or left out: the host NetStudio picks",
                },
                "description": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "everyone_access": {"enum": ["", None, "read", "write", "admin"]},
                "shared_with": {"type": "array", "items": {"type": "string"}},
                "share_access": {"enum": ["read", "write", "admin"]},
                "mgmt_network": {
                    "type": ["integer", "string"],
                    "description": "isolated or an external network id",
                },
            },
        },
        "LabPatch": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "update_images_at_start": {"type": "boolean"},
                "mgmt_network": {"type": ["integer", "string"]},
                "mgmt_outbound": {"type": "boolean"},
            },
        },
    }


@cache
def document() -> dict:
    """Return the OpenAPI 3.1 document."""
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "NetStudio API",
            "version": server_version(),
            "description": "Public API of NetStudio. JSON bodies are 2.5 MB at most, except the"
            " import (70 MB: a 50 MB zip in base64) and the configuration upload (21 MB: 10 MB"
            " of text). Authenticate with a personal API token"
            " (user menu > API tokens): Authorization: Bearer nst_... A token acts as its user"
            " (role and lab shares), narrowed by its scope (read or write). Long operations"
            " answer 202 with an operation: follow GET /operations/{operation_id}.",
        },
        "servers": [{"url": "/api/v1"}],
        "security": [{"bearer": []}],
        "components": {
            "securitySchemes": {
                "bearer": {"type": "http", "scheme": "bearer", "bearerFormat": "nst_ token"}
            },
            "schemas": _schemas(),
        },
        "paths": _paths(),
    }
