"""Templates, once, for the Templates page, the template page, the REST API and the MCP tools:
list, read, create, change, enable, disable, delete, and the defaults the form fills per kind.

``TemplateCrud(user)``: every role with an account lists the templates of the studio palette
(the enabled ones; every one for administrators); the rest is for administrators.

The values are checked by ``TemplateEditor``, the form of the template page with its rows,
whatever the caller: the API turns its JSON into the post of that page (``template_post``), so
a value is refused the same way everywhere. A field left out on a change keeps its value; on a
create it takes what the page fills when the kind and the category are picked (the kind's
values, then the category's icon, management services and extraction).

Files: the startup configuration is text (``startup_config``); the license file is
``{"name", "content"}`` (text, 256 KB at most) and is write-only: stored encrypted, never
returned (a read says ``has_license`` and the file name, as the page); the icon is
``{"name", "content"}`` for an SVG or ``{"name", "content_base64"}`` for an image (256 KB at
most), cleaned into an SVG as on the page. The password of the default login is the one the
lab image ships with: the page shows it to every user, and so does a read.
"""

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass

from django.http import QueryDict
from django.utils.datastructures import MultiValueDict

from apps.catalog.forms.template import CATEGORY_DEFAULTS, TemplateEditor, library_platforms
from apps.catalog.images.services.platform import KIND_PLATFORMS
from apps.catalog.models import Template
from apps.catalog.services import kind_defaults, templates
from apps.core.allowed import denied_templates
from apps.core.args import as_upload
from apps.core.errors import BadRequest, Conflict, Forbidden, Invalid, NotFound, form_errors
from apps.labs.services.access import is_administrator, role_of

#: Fields of the template form that are text.
TEXT_FIELDS = (
    "name",
    "vendor",
    "category",
    "netmap_type",
    "kind",
    "default_image",
    "if_pattern",
    "startup_config",
    "credentials_username",
    "credentials_password",
    "credentials_hint",
    "clab_type",
    "console_command",
)
#: Fields of the template form that are numbers (``if_start`` 0 or 1).
NUMBER_FIELDS = ("if_start", "if_max", "cpu", "memory_gb")
#: Switches of the template form.
FLAG_FIELDS = ("allow_any_image", "config_extraction", "license_remove", "icon_remove")
#: The repeated rows: the prefix the page posts and the columns of a row.
ROWS = {
    "services": ("svc", ("service", "port", "protocol", "default_on", "enable")),
    "port_forwards": ("fwd", ("port", "protocol", "description", "web")),
    "env": ("env", ("key", "value")),
    "volumes": ("vol", ("name", "path")),
}
#: The files: the form field each one fills.
FILES = {"license_file": "license_file", "icon_file": "icon_file"}
#: Every field a template takes through the API.
TEMPLATE_FIELDS = (
    *TEXT_FIELDS,
    *NUMBER_FIELDS,
    *FLAG_FIELDS,
    "allowed_images",
    *ROWS,
    *FILES,
)


def _admin(user) -> None:
    """Refuse anyone but an administrator (403 ``admin_only``)."""
    if not is_administrator(user):
        raise Forbidden("Only administrators can do this.", code="admin_only")


def _pk(value) -> int:
    """Return ``value`` as an id (404 for one that is not a number)."""
    try:
        return int(value)
    except TypeError, ValueError:
        raise NotFound("No template matches the given id.") from None


def template_values(template: Template) -> dict:
    """Return the values of a saved ``template`` as the API takes them (no license, no icon)."""
    references = list(template.images.values_list("reference", flat=True))
    return {
        "name": template.name,
        "vendor": template.vendor,
        "category": template.category,
        "netmap_type": template.netmap_type,
        "kind": template.kind,
        "default_image": template.default_image,
        "allowed_images": [ref for ref in references if ref != template.default_image],
        "if_pattern": template.if_pattern,
        "if_start": template.if_start,
        "if_max": template.if_max,
        "cpu": template.cpu_display,
        "memory_gb": template.memory_display,
        "allow_any_image": template.allow_any_image,
        "startup_config": template.startup_config,
        "credentials_username": template.credentials_username,
        "credentials_password": template.credentials_password,
        "credentials_hint": template.credentials_hint,
        "clab_type": template.clab_type,
        "console_command": template.console_command,
        "config_extraction": template.config_extraction,
        "services": list(
            template.services.values("service", "port", "protocol", "default_on", "enable")
        ),
        "port_forwards": list(
            template.port_forwards.values("port", "protocol", "description", "web")
        ),
        "env": list(template.env.values("key", "value")),
        "volumes": list(template.volumes.values("name", "path")),
    }


def new_template_values(kind: str, category: str) -> dict:
    """Return what the page fills on a new template when ``kind`` and ``category`` are picked:
    the kind's values (and the library image it proposes), then the icon, the management
    services and the extraction of the category. An icon the kind sets wins, as on the page."""
    kinds = kind_defaults.form_defaults(library_platforms(), KIND_PLATFORMS)
    values = dict(kinds.get(kind, {}))
    category = category or values.get("category", "")
    values.update(CATEGORY_DEFAULTS.get(category, CATEGORY_DEFAULTS[""]))
    if "netmap_type" in kinds.get(kind, {}):
        values["netmap_type"] = kinds[kind]["netmap_type"]
    if kind in kinds and "config_extraction" in kinds[kind]:
        # The kind says whether it can extract; an app never does (the model forces it).
        values["config_extraction"] = kinds[kind]["config_extraction"] and category != "app"
    values["services"] = [dict(row) for row in values.get("services", [])]
    return values


def _text(name: str, value) -> str:
    """Return a text field as the page posts it (null: empty)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BadRequest(f"{name} must be a string.")
    return value


def _number(name: str, value) -> str:
    """Return a number field as the page posts it."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise BadRequest(f"{name} must be a number.")
    return str(value)


def _rows(name: str, value) -> list[dict]:
    """Return the rows of ``name`` (a list of objects with its columns only)."""
    columns = ROWS[name][1]
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(row, Mapping) for row in value):
        raise BadRequest(f"{name} must be a list of objects ({', '.join(columns)}).")
    for row in value:
        unknown = sorted(set(row) - set(columns))
        if unknown:
            raise BadRequest(f"A row of {name} takes {', '.join(columns)}, not {unknown[0]}.")
    return value


def _cell(name: str, column: str, value) -> str:
    """Return one cell of a row as the page posts it."""
    if name == "services" and column == "default_on":
        if value is None:
            return "yes"
        if not isinstance(value, bool):
            raise BadRequest("default_on of a service must be true or false.")
        return "yes" if value else "no"
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise BadRequest(f"{column} of a row of {name} must be a string or a number.")
    return str(value)


def _upload(name: str, value):
    """Return the file ``{"name", "content"}`` or ``{"name", "content_base64"}`` as an upload
    (None for null)."""
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) - {"name", "content", "content_base64"}:
        raise BadRequest(f"{name} must be an object: name, and content or content_base64.")
    filename = value.get("name")
    if not isinstance(filename, str) or not filename.strip():
        raise BadRequest(f"Give the name of {name}.")
    content, encoded = value.get("content"), value.get("content_base64")
    if isinstance(content, str) and encoded is None:
        return as_upload(filename, content.encode())
    if isinstance(encoded, str) and content is None:
        try:
            return as_upload(filename, base64.b64decode(encoded, validate=True))
        except binascii.Error, ValueError:
            raise BadRequest(f"content_base64 of {name} is not base64.") from None
    raise BadRequest(f"Send {name} with content (text) or content_base64.")


def template_post(values: Mapping) -> tuple[QueryDict, MultiValueDict]:
    """Return ``values`` (the API fields) as the post and the files of the template page."""
    post = QueryDict(mutable=True)
    for name in TEXT_FIELDS:
        if name in values:
            post[name] = _text(name, values[name])
    for name in NUMBER_FIELDS:
        if name in values:
            post[name] = _number(name, values[name])
    for name in FLAG_FIELDS:
        flag = values.get(name)
        if flag is not None and not isinstance(flag, bool):
            raise BadRequest(f"{name} must be true or false.")
        if flag:
            post[name] = "on"
    allowed = values.get("allowed_images") or []
    if not isinstance(allowed, list) or not all(isinstance(ref, str) for ref in allowed):
        raise BadRequest("allowed_images must be a list of image references.")
    post.setlist("allowed_images", allowed)
    for name, (prefix, columns) in ROWS.items():
        rows = _rows(name, values.get(name))
        for column in columns:
            post.setlist(f"{prefix}_{column}", [_cell(name, column, r.get(column)) for r in rows])
    post["svc_present"] = "1"
    files = MultiValueDict()
    for name, field in FILES.items():
        upload = _upload(name, values.get(name))
        if upload is not None:
            files[field] = upload
    return post, files


def editor_errors(editor: TemplateEditor) -> dict[str, list[str]]:
    """Return the errors of the template form and its rows, per field: ``services[0].port``
    for a row."""
    errors = form_errors(editor.form) if editor.form.is_bound else {}
    for name, (_, _) in ROWS.items():
        rows = getattr(editor, name)
        if rows.error:
            errors[name] = [rows.error]
        for index, row in enumerate(rows.rows):
            for column, message in row.errors.items():
                errors[f"{name}[{index}].{column}"] = [message]
    return errors


def invalid_editor(editor: TemplateEditor) -> Invalid:
    """Return the 422 of a template that was not saved, its errors per field."""
    errors = editor_errors(editor)
    first = next((items[0] for items in errors.values() if items), "")
    return Invalid(
        f"The template was not saved. {first}".strip(), details={"fields": errors}, form=editor
    )


@dataclass
class TemplateDetail:
    """A template and the labs, nodes and stacks that use it."""

    template: Template
    usage: templates.Usage


class TemplateCrud:
    """What ``user`` may read and do on the templates."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self):
        """Return the templates by name: the enabled ones, or every one for administrators."""
        if role_of(self.user) is None:
            raise NotFound("No templates.")
        templates = Template.objects.prefetch_related(
            "services", "port_forwards", "images", "env", "volumes"
        )
        if not is_administrator(self.user):
            templates = templates.filter(enabled=True)
        templates = templates.exclude(pk__in=denied_templates(self.user))
        return templates.order_by("name")

    def _get(self, template_id) -> Template:
        """Return template ``template_id`` (administrators; 404 for an unknown id)."""
        _admin(self.user)
        template = Template.objects.filter(pk=_pk(template_id)).first()
        if template is None:
            raise NotFound("No template matches the given id.")
        return template

    def get(self, template_id) -> TemplateDetail:
        """Return a template and its usage, as the template page shows them."""
        template = self._get(template_id)
        return TemplateDetail(template, templates.usage(template))

    def defaults(self) -> dict:
        """Return what the form fills when a kind or a category is picked (administrators):
        ``kinds`` (the values of each containerlab kind, with the library image it proposes)
        and ``categories`` (icon, management services, extraction)."""
        _admin(self.user)
        return {
            "kinds": kind_defaults.form_defaults(library_platforms(), KIND_PLATFORMS),
            "categories": {
                str(key): {**value, "netmap_type": str(value["netmap_type"])}
                for key, value in CATEGORY_DEFAULTS.items()
                if key
            },
        }

    def save(self, post, files=None, template_id=None) -> Template:
        """Create a template, or change one (``template_id``), from the post of its page.
        ``Invalid`` carries the ``TemplateEditor`` with its errors."""
        _admin(self.user)
        instance = self._get(template_id) if template_id is not None else None
        editor = TemplateEditor(post, files, instance=instance)
        if not editor.is_valid():
            raise invalid_editor(editor)
        return editor.save(user=self.user)

    def create(self, data: Mapping) -> Template:
        """Create a template from API values: a field left out takes what the page fills for
        the kind and the category given."""
        _admin(self.user)
        kind, category = data.get("kind"), data.get("category")
        values = new_template_values(
            kind if isinstance(kind, str) else "", category if isinstance(category, str) else ""
        )
        post, files = template_post({**values, **data})
        return self.save(post, files)

    def update(self, template_id, data: Mapping) -> Template:
        """Change a template from API values: a field left out keeps its value, the license
        and the icon too (``license_remove``, ``icon_remove`` drop them)."""
        template = self._get(template_id)
        post, files = template_post({**template_values(template), **data})
        return self.save(post, files, template.pk)

    def set_enabled(self, template_id, enabled: bool) -> Template:
        """Show a template in the studio palette, or hide it (labs keep their nodes)."""
        template = self._get(template_id)
        templates.set_enabled(template, bool(enabled))
        return template

    def delete(self, template_id) -> Template:
        """Delete a template no lab and no stack uses (409 ``in_use``: disable it instead)."""
        template = self._get(template_id)
        try:
            templates.delete_template(template)
        except templates.TemplateInUse as error:
            raise Conflict(str(error), code="in_use") from None
        return template
