"""Templates (administrators, but the palette list): the Templates page and the template
page.

Each action calls one method of ``TemplateCrud``, the service the pages call, so the checks
(the template form and its rows) and the refusals (a template in use is not deleted) are the
same. The license file is write-only: taken by ``create_template`` and ``update_template``,
never returned (``has_license`` and ``license_filename``, as the page). The password of the
default login is returned as the page shows it to every user: it is the one the lab image
ships with, not a secret of NetStudio.
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.errors import BadRequest
from apps.catalog.services.template_crud import (
    TEMPLATE_FIELDS,
    TemplateCrud,
    TemplateDetail,
    template_values,
)
from apps.core.args import refuse_unknown
from apps.labs.services.studio import template_data


def template_detail(detail: TemplateDetail) -> dict:
    """Return a template as its page shows it, with what uses it. No license text."""
    template, usage = detail.template, detail.usage
    first = template.interface_name(1) if template.if_max else None
    last = template.interface_name(template.if_max) if template.if_max else None
    return {
        "id": template.pk,
        "slug": template.slug,
        **template_values(template),
        "enabled": template.enabled,
        "login": template.login_hint or None,
        "interfaces": {"first": first, "last": last},
        "has_license": template.has_license,
        "license_filename": template.license_filename or None,
        "has_icon": bool(template.icon_svg),
        "icon_url": template.icon_url or None,
        "usage": {
            "labs": usage.labs,
            "nodes": usage.nodes,
            "stacks": usage.stacks,
            "delete_refused": usage.reason or None,
        },
        "updated_by": serialize.user_ref(template.updated_by),
        "created_at": serialize.when(template.created_at),
        "updated_at": serialize.when(template.updated_at),
    }


def get_template(caller: Caller, template_id) -> dict:
    """Return one template as its page shows it (administrators)."""
    return template_detail(TemplateCrud(caller.user).get(template_id))


def template_defaults(caller: Caller) -> dict:
    """Return what the template form fills per kind and per category (administrators)."""
    return TemplateCrud(caller.user).defaults()


def create_template(caller: Caller, data: dict) -> dict:
    """Create a template with the fields of its page; a field left out takes what the page
    fills for the kind and the category."""
    caller.require_write()
    refuse_unknown(data, TEMPLATE_FIELDS, "A template")
    template = TemplateCrud(caller.user).create(data)
    return get_template(caller, template.pk)


def update_template(caller: Caller, template_id, data: dict) -> dict:
    """Change a template: a field left out keeps its value (license and icon included)."""
    caller.require_write()
    if not data:
        raise BadRequest("Send at least one field of the template.")
    refuse_unknown(data, TEMPLATE_FIELDS, "A template")
    template = TemplateCrud(caller.user).update(template_id, data)
    return get_template(caller, template.pk)


def set_template_enabled(caller: Caller, template_id, data: dict) -> dict:
    """Show a template in the studio palette or hide it: ``enabled`` true or false."""
    caller.require_write()
    refuse_unknown(data, ("enabled",), "This call")
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        raise BadRequest("enabled must be true or false.")
    template = TemplateCrud(caller.user).set_enabled(template_id, enabled)
    return get_template(caller, template.pk)


def delete_template(caller: Caller, template_id) -> dict:
    """Delete a template no lab and no stack uses (409 ``in_use``: disable it instead)."""
    caller.require_write()
    return {"deleted": TemplateCrud(caller.user).delete(template_id).name}


def list_templates(caller: Caller) -> list[dict]:
    """Return the templates of the studio palette (enabled ones; every one for
    administrators, with ``enabled``), each with its ``id`` (``/templates/<id>``)."""
    return [
        {"id": template.pk, **template_data(template)}
        for template in TemplateCrud(caller.user).list()
    ]
