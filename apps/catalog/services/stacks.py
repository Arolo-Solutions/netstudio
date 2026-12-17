"""Catalog services of the stacks: check, list, usage, enable, delete.

``check_definition`` adds to the pure checks of ``stack_definition.parse_definition`` the ones
that read the database: each member names an app template of the catalog (refused otherwise),
and its image is in the library (a warning: an administrator may write the stack before
pulling the image; the lab validation then says "not in the library", as for any node).

Usage counts the ``labs.LabStack`` instances made from a stack (``related_name="instances"``,
``on_delete=PROTECT``): a used stack can only be disabled.
"""

from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import ProtectedError
from django.utils.text import slugify

from apps.catalog.models import Stack, Template
from apps.catalog.services.stack_definition import parse_definition
from apps.core import events


class StackInUse(Exception):
    """The stack has instances in labs: it can only be disabled."""


@dataclass
class CheckedDefinition:
    """A checked definition: the stored form (None with errors), errors and warnings."""

    definition: dict | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class StackUsage:
    """Labs and instances made from a stack."""

    labs: list[str] = field(default_factory=list)
    instances: int = 0

    @property
    def lab_count(self) -> int:
        """Number of labs that use the stack."""
        return len(self.labs)


def check_definition(text: str) -> CheckedDefinition:
    """Check ``text`` (shape, placeholders, allow-list, templates); warn on missing images."""
    from apps.catalog.models import Image

    parsed = parse_definition(text)
    result = CheckedDefinition(errors=list(parsed.errors))
    if parsed.definition is None:
        return result
    members = parsed.definition["members"]
    templates = {
        template.slug: template
        for template in Template.objects.filter(slug__in={m["template"] for m in members})
    }
    for member in members:
        template = templates.get(member["template"])
        where = f"members.{member['key']}.template"
        if template is None:
            result.errors.append(f"{where}: no template {member['template']!r}.")
        elif not template.is_app:
            result.errors.append(
                f"{where}: {template.name} is not an app template; a stack holds apps only."
            )
    if result.errors:
        return result
    library = set(
        Image.objects.live().filter(status=Image.Status.READY).values_list("reference", flat=True)
    )
    for member in members:
        image = member["image"] or templates[member["template"]].default_image
        if image not in library:
            result.warnings.append(
                f"{member['key']}: image {image} is not in the library yet; pull it before a lab"
                " starts the stack."
            )
    result.definition = parsed.definition
    return result


def list_stacks(search: str = "", state: str = ""):
    """Return the stacks matching ``search`` (name, description, member) and ``state``.

    Our own products come first, then the others, each group by name.
    """
    from apps.catalog.services.templates import STATE_DISABLED, STATE_ENABLED

    rows = Stack.objects.arolo_first()
    if state == STATE_ENABLED:
        rows = rows.filter(enabled=True)
    elif state == STATE_DISABLED:
        rows = rows.filter(enabled=False)
    words = search.lower().split()
    if not words:
        return list(rows)
    return [
        stack
        for stack in rows
        if all(
            word in f"{stack.name} {stack.description} {' '.join(stack.member_keys)}".lower()
            for word in words
        )
    ]


def stack_rows(search: str = "", state: str = "") -> list[dict]:
    """Rows of the Stacks section of the catalog: each stack, its usage and its web forwards."""
    rows = list_stacks(search, state)
    usage = usage_by_stack(rows)
    return [
        {
            "stack": stack,
            "usage": usage[stack.pk],
            "web_forwards": (stack.member(stack.web) or {}).get("forwards", []),
        }
        for stack in rows
    ]


def usage_by_stack(stacks) -> dict[int, StackUsage]:
    """Return the usage of each stack, by id, in one query."""
    from apps.labs.models import LabStack

    result = {stack.pk: StackUsage() for stack in stacks}
    if not result:
        return result
    rows = LabStack.objects.filter(stack_id__in=result).values_list("stack_id", "lab__name")
    for stack_id, lab_name in rows:
        usage = result[stack_id]
        usage.instances += 1
        if lab_name not in usage.labs:
            usage.labs.append(lab_name)
    for usage in result.values():
        usage.labs.sort()
    return result


def usage(stack: Stack) -> StackUsage:
    """Return the usage of one stack."""
    return usage_by_stack([stack])[stack.pk]


def save_stack(stack: Stack, user=None) -> Stack:
    """Check and save ``stack`` (``full_clean`` parses the definition)."""
    if not stack.slug:
        stack.slug = slugify(stack.name)[:100]
    stack.full_clean()
    stack.updated_by = user if user is not None and user.is_authenticated else None
    code = "stack.changed" if stack.pk else "stack.created"
    changes = events.saved_changes(stack)
    stack.save()
    events.record(code, f"Stack {stack.name}", changes=changes)
    return stack


def set_enabled(stack: Stack, enabled: bool) -> None:
    """Show (``enabled``) or hide the stack in the studio palette."""
    stack.enabled = enabled
    if changes := events.saved_changes(stack, ["enabled"]):
        events.record("stack.changed", f"Stack {stack.name}", changes=changes)
    Stack.objects.filter(pk=stack.pk).update(enabled=enabled)


def delete_stack(stack: Stack) -> None:
    """Delete an unused stack; raise ``StackInUse`` when a lab has an instance of it."""
    try:
        with transaction.atomic():
            stack.delete()
            events.record("stack.deleted", f"Stack {stack.name}")
    except ProtectedError:
        count = usage(stack).lab_count
        raise StackInUse(
            f"Stack {stack.name} is used by {count} lab{'s' if count != 1 else ''}: disable it"
            " instead."
        ) from None


def last_provisioning(stack: Stack, limit: int = 8) -> list[dict]:
    """The last provisioning of each instance of ``stack`` (newest labs first): the run, and the
    first step that failed in it, for the side panel of the stack page."""
    from apps.labs.models import LabStack
    from apps.operations.services import provision

    rows = []
    instances = (
        LabStack.objects.filter(stack=stack).select_related("lab").order_by("-lab_id", "name")
    )
    for instance in instances[:limit]:
        run = provision.last_run(instance)
        steps = (run or {}).get("steps") or []
        failed = next((s for s in steps if s.get("status") == "failed"), None)
        rows.append({"instance": instance, "run": run, "failed": failed})
    return rows
