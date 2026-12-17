"""The administration paths of the OpenAPI document (``apps.api.openapi``): the teams, the
users and the templates.

Kept apart because the main module is long; ``openapi._paths`` merges them.
"""


def account_paths() -> dict:
    """Return the ``paths`` of the teams and the users."""
    # Here: the main module imports this one inside ``_paths``.
    from apps.api.openapi import PAGE, _json, _op, _path_param

    write_errors = (400, 401, 403, 404, 409, 422, 429)
    team_id = _path_param("team_id", description="Team id")
    user_id = _path_param("user_id", description="User id")
    team = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "description": {"type": "string"},
            "members": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "The exact member list: user ids or usernames",
            },
        },
        "additionalProperties": False,
    }
    role = {"enum": ["administrator", "lab_user", "viewer"]}
    new_user = {
        "type": "object",
        "required": ["username", "password"],
        "properties": {
            "username": {"type": "string"},
            "email": {"type": "string"},
            "first_name": {"type": "string"},
            "last_name": {"type": "string"},
            "role": {**role, "description": "Default lab_user"},
            "password": {
                "type": "string",
                "description": "Write-only: never returned. Checked by the password validators.",
            },
        },
        "additionalProperties": False,
    }
    refused = (
        " 409 `refused` as on the Users tab: one's own role or account, the last active"
        " administrator."
    )
    return {
        "/teams": {
            "get": _op("Teams, by name (paged)", "Teams", params=PAGE),
            "post": _op(
                "Create a team",
                "Teams",
                ok=201,
                request=_json({**team, "required": ["name"]}),
                errors=write_errors,
                description="The fields of the New team dialog, checked by its form.",
            ),
        },
        "/teams/{team_id}": {
            "get": _op("A team, its members and its lab shares", "Teams", params=[team_id]),
            "patch": _op(
                "Change a team",
                "Teams",
                request=_json(team),
                errors=write_errors,
                params=[team_id],
                description="A field left out keeps its value; `members` is the exact list.",
            ),
            "delete": _op(
                "Delete a team",
                "Teams",
                params=[team_id],
                description="Its memberships and its lab shares go with it.",
            ),
        },
        "/users": {
            "get": _op(
                "Accounts, by name (paged)",
                "Users",
                params=PAGE,
                description="Role, active, sso, owned labs, teams. No password.",
            ),
            "post": _op(
                "Create a local account",
                "Users",
                ok=201,
                request=_json(new_user),
                errors=write_errors,
                description="The New user dialog. The password is taken, never returned.",
            ),
        },
        "/users/{user_id}": {"get": _op("An account", "Users", params=[user_id])},
        "/users/{user_id}/role": {
            "put": _op(
                "Set the role of an account",
                "Users",
                request=_json(
                    {
                        "type": "object",
                        "required": ["role"],
                        "properties": {"role": role},
                        "additionalProperties": False,
                    }
                ),
                errors=write_errors,
                params=[user_id],
                description="A demoted superuser stops being one." + refused,
            )
        },
        "/users/{user_id}/password": {
            "put": _op(
                "Set the password of a local account",
                "Users",
                request=_json(
                    {
                        "type": "object",
                        "required": ["password"],
                        "properties": {"password": {"type": "string"}},
                        "additionalProperties": False,
                    }
                ),
                errors=write_errors,
                params=[user_id],
                description="The password is taken, never returned. 409 `refused` for an"
                " account from the SSO; 403 `own_account` for the token's own user (Change"
                " password of the user menu only).",
            )
        },
        "/users/{user_id}/active": {
            "put": _op(
                "Deactivate or reactivate an account",
                "Users",
                request=_json(
                    {
                        "type": "object",
                        "required": ["active"],
                        "properties": {"active": {"type": "boolean"}},
                        "additionalProperties": False,
                    }
                ),
                errors=write_errors,
                params=[user_id],
                description="A deactivated account cannot sign in and its API tokens stop"
                " working; nothing is deleted." + refused,
            )
        },
    }


def template_paths() -> dict:
    """Return the ``paths`` of the templates."""
    from apps.api.openapi import _json, _op, _path_param

    write_errors = (400, 401, 403, 404, 409, 422, 429)
    template_id = _path_param("template_id", description="Template id")
    text = {"type": ["string", "null"]}
    file = {
        "type": ["object", "null"],
        "required": ["name"],
        "properties": {
            "name": {"type": "string"},
            "content": {"type": "string", "description": "The file as text"},
            "content_base64": {"type": "string", "description": "The file as base64"},
        },
        "additionalProperties": False,
    }

    def rows(columns: dict) -> dict:
        """A list of rows with ``columns``."""
        return {
            "type": "array",
            "items": {"type": "object", "properties": columns, "additionalProperties": False},
        }

    port = {"type": ["integer", "string"]}
    protocol = {"enum": ["tcp", "udp"]}
    template = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "vendor": {"type": "string"},
            "category": {"enum": ["router", "firewall", "app"]},
            "netmap_type": {"type": "string"},
            "kind": {"type": "string"},
            "default_image": {"type": "string"},
            "allowed_images": {"type": "array", "items": {"type": "string"}},
            "if_pattern": {"type": "string"},
            "if_start": {"enum": [0, 1]},
            "if_max": {"type": ["integer", "string"]},
            "cpu": {"type": ["number", "string"]},
            "memory_gb": {"type": ["number", "string"]},
            "allow_any_image": {"type": "boolean"},
            "startup_config": text,
            "credentials_username": text,
            "credentials_password": {
                **text,
                "description": "The default login of the image, shown to users",
            },
            "credentials_hint": text,
            "clab_type": text,
            "console_command": text,
            "config_extraction": {"type": "boolean"},
            "services": rows(
                {
                    "service": {"type": "string"},
                    "port": port,
                    "protocol": protocol,
                    "default_on": {"type": "boolean"},
                    "enable": {"type": "string"},
                }
            ),
            "port_forwards": rows(
                {
                    "port": port,
                    "protocol": protocol,
                    "description": {"type": "string"},
                    "web": {"enum": ["", "none", "http", "https"]},
                }
            ),
            "env": rows({"key": {"type": "string"}, "value": {"type": "string"}}),
            "volumes": rows({"name": {"type": "string"}, "path": {"type": "string"}}),
            "license_file": {
                **file,
                "description": "Text, 256 KB at most. Write-only: never returned",
            },
            "license_remove": {"type": "boolean"},
            "icon_file": {
                **file,
                "description": "SVG as content, or PNG, JPEG, GIF, WebP as content_base64;"
                " 256 KB at most",
            },
            "icon_remove": {"type": "boolean"},
        },
        "additionalProperties": False,
    }
    checked = (
        "Checked by the form of the template page and its rows (422 with `details.fields`,"
        " `services[0].port` for a row). The license is never returned: `has_license` and"
        " `license_filename`."
    )
    return {
        "/templates": {
            "get": _op(
                "Templates of the studio palette",
                "Templates",
                description="Every role: the enabled ones; administrators: every one.",
            ),
            "post": _op(
                "Create a template",
                "Templates",
                ok=201,
                request=_json(template),
                errors=write_errors,
                description="A field left out takes what the page fills for the kind and the"
                " category (`/template-defaults`). " + checked,
            ),
        },
        "/templates/{template_id}": {
            "get": _op(
                "A template as its page shows it, with its usage",
                "Templates",
                params=[template_id],
            ),
            "patch": _op(
                "Change a template",
                "Templates",
                request=_json(template),
                errors=write_errors,
                params=[template_id],
                description="A field left out keeps its value; rows given replace the rows. "
                + checked,
            ),
            "delete": _op(
                "Delete a template",
                "Templates",
                errors=write_errors,
                params=[template_id],
                description="409 `in_use` while a lab or a stack uses it: disable it instead.",
            ),
        },
        "/templates/{template_id}/enabled": {
            "put": _op(
                "Show or hide a template in the studio palette",
                "Templates",
                request=_json(
                    {
                        "type": "object",
                        "required": ["enabled"],
                        "properties": {"enabled": {"type": "boolean"}},
                        "additionalProperties": False,
                    }
                ),
                errors=write_errors,
                params=[template_id],
            )
        },
        "/template-defaults": {
            "get": _op(
                "What the template form fills per kind and per category",
                "Templates",
            )
        },
    }
