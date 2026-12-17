"""Template services: listing, usage, saving with the children, enable, disable, delete.

Usage counts the lab nodes created from a template (``labs.Node.template``,
``related_name="nodes"``, ``on_delete=PROTECT``). ``usage_by_template`` finds that relation
through the model meta, without importing the labs app; without the relation every template is
unused.

"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import ProtectedError, Q, QuerySet

from apps.catalog.models import (
    Stack,
    Template,
    TemplateEnv,
    TemplateImage,
    TemplatePortForward,
    TemplateService,
    TemplateVolume,
)
from apps.catalog.services import icons
from apps.core import events

#: Descriptions read as a web port when nothing says (issue #4): only the exact scheme
#: names, so a free text never publishes a port by accident (catalog 0009, labs 0005).
WEB_DESCRIPTIONS = {"http": TemplatePortForward.Web.HTTP, "https": TemplatePortForward.Web.HTTPS}


def described_web(protocol: str, description: str) -> str:
    """Return the ``web`` a description alone gives a forward: ``http`` or ``https`` for a TCP
    port described exactly "HTTP" or "HTTPS", ``none`` otherwise."""
    if protocol != TemplatePortForward.Protocol.TCP:
        return TemplatePortForward.Web.NONE
    return WEB_DESCRIPTIONS.get(description.strip().lower(), TemplatePortForward.Web.NONE)


#: Reverse accessor of ``labs.Node.template``.
NODES_RELATION = "nodes"

#: Category groups of the list page and of the studio palette, with their icon.
GROUPS = (
    (Template.Category.ROUTER, "Routers", "swap"),
    (Template.Category.FIREWALL, "Firewalls", "shield"),
    (Template.Category.APP, "Apps", "server"),
)
CATEGORY_ICONS = {category: icon for category, _, icon in GROUPS}
GROUP_TITLES = {category: title for category, title, _ in GROUPS}

#: Values of the state filter of the list page.
STATE_ENABLED = "enabled"
STATE_DISABLED = "disabled"


class TemplateInUse(Exception):
    """The template is used by a lab or a stack: it can only be disabled."""


@dataclass
class Usage:
    """Labs and nodes created from a template, and the stacks that have a member on it."""

    labs: list[str] = field(default_factory=list)
    nodes: int = 0
    stacks: list[str] = field(default_factory=list)

    @property
    def locked(self) -> bool:
        """True when a lab or a stack uses the template: it cannot be deleted."""
        return bool(self.nodes or self.stacks)

    @property
    def reason(self) -> str:
        """Why the template cannot be deleted, in words ("" when it can)."""
        parts = []
        if self.nodes:
            parts.append(f"{self.lab_count} lab{'s' if self.lab_count != 1 else ''}")
        if self.stacks:
            parts.append(
                f"the stack{'s' if len(self.stacks) != 1 else ''} {', '.join(self.stacks)}"
            )
        return " and ".join(parts)

    @property
    def lab_count(self) -> int:
        """Number of labs that use the template."""
        return len(self.labs)


def _node_model():
    """Return the model of ``labs.Node`` once it points at templates, else None."""
    for relation in Template._meta.related_objects:
        if relation.get_accessor_name() == NODES_RELATION:
            return relation.related_model
    return None


def usage_by_template(templates: Iterable[Template]) -> dict[int, Usage]:
    """Return the usage of each template, by template id, in one query."""
    templates = list(templates)
    result = {template.pk: Usage() for template in templates}
    if not result:
        return result
    by_slug = {template.slug: template.pk for template in templates}
    for stack in Stack.objects.order_by("name"):
        for slug in {member["template"] for member in stack.members}:
            if slug in by_slug:
                result[by_slug[slug]].stacks.append(stack.name)
    node_model = _node_model()
    if node_model is None:
        return result
    rows = node_model.objects.filter(template_id__in=result).values_list("template_id", "lab__name")
    for template_id, lab_name in rows:
        usage = result[template_id]
        usage.nodes += 1
        if lab_name not in usage.labs:
            usage.labs.append(lab_name)
    for usage in result.values():
        usage.labs.sort()
    return result


def usage(template: Template) -> Usage:
    """Return the labs and nodes created from ``template``."""
    return usage_by_template([template])[template.pk]


def list_templates(search: str = "", vendor: str = "", state: str = "") -> QuerySet[Template]:
    """Return the templates filtered like the toolbar of the list page."""
    templates = Template.objects.prefetch_related("services", "port_forwards")
    search = search.strip()
    if search:
        templates = templates.filter(
            Q(name__icontains=search)
            | Q(vendor__icontains=search)
            | Q(kind__icontains=search)
            | Q(default_image__icontains=search)
        )
    if vendor:
        templates = templates.filter(vendor=vendor)
    if state == STATE_ENABLED:
        templates = templates.filter(enabled=True)
    elif state == STATE_DISABLED:
        templates = templates.filter(enabled=False)
    return templates.order_by("name")


def grouped(templates: Iterable[Template]) -> list[dict]:
    """Group ``templates`` by category, in palette order, each row with its usage.

    Every group is returned, empty ones included, so the page keeps its three sections.
    """
    templates = list(templates)
    usages = usage_by_template(templates)
    return [
        {
            "category": category,
            "title": title,
            "icon": icon,
            "rows": [
                {"template": template, "usage": usages[template.pk]}
                for template in templates
                if template.category == category
            ],
        }
        for category, title, icon in GROUPS
    ]


def vendors() -> list[str]:
    """Return the vendors of the catalog, for the vendor filter."""
    return list(Template.objects.order_by("vendor").values_list("vendor", flat=True).distinct())


def save_template(
    template: Template,
    *,
    images: Iterable[str],
    port_forwards: Iterable[dict],
    env: Iterable[dict],
    volumes: Iterable[dict],
    services: Iterable[dict] | None = None,
    user=None,
) -> Template:
    """Save ``template`` and replace its children, in one transaction.

    ``images`` are the allowed references (the default image is always one of them);
    ``port_forwards``, ``env``, ``volumes`` and ``services`` are lists of field dicts, already
    validated; ``services`` None leaves the management services as they are.
    Changes apply to nodes created afterwards: existing nodes keep their settings.
    """
    references = [ref for ref in dict.fromkeys([template.default_image, *images]) if ref]
    with transaction.atomic():
        template.updated_by = user
        code = "template.changed" if template.pk else "template.created"
        changes = events.saved_changes(template)
        template.save()
        events.record(code, f"Template {template.name}", changes=changes)
        template.images.all().delete()
        TemplateImage.objects.bulk_create(
            TemplateImage(template=template, reference=reference) for reference in references
        )
        # A row without ``web`` (a page or an API call without the column, issue #4) keeps the
        # ``web`` of its port, or follows its description on a new port; a row that carries one
        # sets it. A stored ``none`` so always means "not a web app" (``default_web``).
        webs = {
            (forward.port, forward.protocol): forward.web
            for forward in template.port_forwards.all()
        }
        template.port_forwards.all().delete()
        TemplatePortForward.objects.bulk_create(
            TemplatePortForward(
                template=template,
                **{
                    "web": webs.get(
                        (row["port"], row["protocol"]),
                        described_web(row["protocol"], row.get("description", "")),
                    ),
                    **row,
                },
            )
            for row in port_forwards
        )
        if services is not None:
            template.services.all().delete()
            TemplateService.objects.bulk_create(
                TemplateService(template=template, **row) for row in services
            )
        template.env.all().delete()
        TemplateEnv.objects.bulk_create(TemplateEnv(template=template, **row) for row in env)
        template.volumes.all().delete()
        if template.is_app:
            TemplateVolume.objects.bulk_create(
                TemplateVolume(template=template, **row) for row in volumes
            )
    return template


def default_forwards(template: Template) -> list[dict]:
    """Return the forwards a new node of ``template`` gets: ``port``, ``protocol``, ``description``.

    The management services ticked by default (described by their name), then the free
    forwards of the template; a port and protocol given twice is kept once.
    """
    rows = [
        {"port": item.port, "protocol": item.protocol, "description": item.get_service_display()}
        for item in template.services.all()
        if item.default_on
    ]
    rows += [
        {
            "port": item.port,
            "protocol": item.protocol,
            "description": item.description,
            # Only a web app is said; for "none", default_web reads the template forward.
            **({"web": item.web} if item.web != TemplatePortForward.Web.NONE else {}),
        }
        for item in template.port_forwards.all()
    ]
    seen: set[tuple[int, str]] = set()
    unique = []
    for row in rows:
        key = (row["port"], row["protocol"])
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def set_enabled(template: Template, enabled: bool) -> None:
    """Enable or disable ``template``. A disabled one leaves the studio palette."""
    template.enabled = enabled
    if changes := events.saved_changes(template, ["enabled"]):
        events.record("template.changed", f"Template {template.name}", changes=changes)
    template.save(update_fields=["enabled", "updated_at"])


def delete_template(template: Template) -> None:
    """Delete an unused template; raise ``TemplateInUse`` when a lab uses it.

    Its images stay in the library.
    """
    with transaction.atomic():
        locked = Template.objects.select_for_update().get(pk=template.pk)
        used = usage(locked)
        if used.locked:
            raise TemplateInUse(f"{locked.name} is used by {used.reason}: disable it instead")
        try:
            locked.delete()
            events.record("template.deleted", f"Template {locked.name}")
        except ProtectedError as exc:  # a node created between the check and the delete
            raise TemplateInUse(f"{locked.name} is used by a lab: disable it instead") from exc


def node_icon_choices() -> list[tuple[str, str]]:
    """Icons a lab node can be drawn with instead of its template's: the NetMap built-in types,
    then the custom icons of the templates (``tpl-<slug>``, labelled with the template name)."""
    choices = list(Template.NetmapType.choices)
    custom = Template.objects.exclude(icon_svg="").order_by("name").values_list("slug", "name")
    choices += [(icons.register_name(slug), name) for slug, name in custom]
    return choices
