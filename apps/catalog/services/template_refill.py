"""Fill the template form from the kind and the category picked.

Picking a containerlab kind fills what the kind says (``KIND_DEFAULTS`` with the newest library
image of the kind, ``kind_defaults.form_defaults``); picking a category moves the icon, the
management services and the configuration extraction (``CATEGORY_DEFAULTS`` of the form).
The page posts the whole form to ``templates:refill`` and swaps back the blocks that
can change (``template/partials/form_fields.html``).

A value the user changed is kept:

- kind: a field the user changed on the page (named in the hidden ``touched`` input, written
  by ``static/js/template-form.js``) never moves; on a saved template only a field
  still empty or equal to the value of the previous kind moves. An icon set by the previous
  kind goes back to the icon of the category when the new kind sets none;
- category: the icon and the services move only while they still equal the defaults of the
  previous category. Extraction is off and locked for a category without extraction (apps),
  back to the category default when leaving it.

The previous kind and category travel in hidden inputs (``kind_before``, ``category_before``).
Each field holding the value of the kind gets a "kind" mark, unless the user changed it.
No form and no request here: the functions take and return plain values.
"""

from dataclasses import dataclass, field
from typing import Any

#: Blocks swapped when the category changes: the fields it moves and the service rows.
CATEGORY_BLOCKS = frozenset({"netmap_type", "config_extraction", "services"})
#: Swapped on every refill: the hidden previous kind and category.
STATE_BLOCK = "state"
#: The note under the kind ("3 values filled from ...").
NOTE_BLOCK = "note"


def _text(value: Any) -> str:
    """``value`` as the form shows it: ``None`` is empty, booleans and numbers as text."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def same(a: Any, b: Any) -> bool:
    """True when ``a`` and ``b`` show the same in the form (``1`` and ``"1"``)."""
    return _text(a) == _text(b)


def _empty(value: Any) -> bool:
    """True for a value the form shows empty."""
    return value is None or (not isinstance(value, bool) and str(value).strip() == "")


def kind_change(
    kinds: dict, before: str, after: str, current: dict, touched: set[str], is_new: bool
) -> dict:
    """The values to set when the kind goes from ``before`` to ``after``: ``{field: value}``,
    only the fields that change.

    ``current`` holds the value shown by each field, ``touched`` the fields the user changed
    on the page, ``is_new`` is True on a template not saved yet (every untouched field moves).
    """
    previous = kinds.get(before) or {}
    values = kinds.get(after)
    if not values:
        return {}
    changes = {}
    for name, value in values.items():
        if name in touched:
            continue
        shown = current.get(name)
        if same(shown, value):
            continue
        if is_new or _empty(shown) or (name in previous and same(shown, previous[name])):
            changes[name] = value
    return changes


def from_kind(kinds: dict, kind: str, current: dict) -> list[str]:
    """The fields whose shown value is the one of ``kind``, for the "kind" marks."""
    values = kinds.get(kind) or {}
    return [name for name, value in values.items() if same(current.get(name), value)]


def kind_marks(kinds: dict, kind: str, current: dict, touched: set[str]) -> set[str]:
    """The fields that show a "kind" mark: equal to the kind and not changed by the user."""
    return set(from_kind(kinds, kind, current)) - touched


def _same_services(rows: list[dict], defaults: list[dict]) -> bool:
    """True when the service rows are the default ones, in order."""
    if len(rows) != len(defaults):
        return False
    return all(
        row.get("service") == expected["service"]
        and _text(row.get("port")) == _text(expected["port"])
        and row.get("protocol") == expected["protocol"]
        and _on(row.get("default_on", True)) == _on(expected["default_on"])
        and _text(row.get("enable")).strip() == _text(expected["enable"]).strip()
        for row, expected in zip(rows, defaults, strict=True)
    )


def _on(value: Any) -> bool:
    """``default_on`` of a service row, posted (``yes`` / ``no``) or stored (a boolean)."""
    return value is True or value == "yes"


@dataclass
class CategoryChange:
    """What a category change moves; ``None`` leaves the value as it is."""

    icon: str | None = None
    services: list[dict] | None = None
    #: The new state of the extraction switch: checked (the lock follows the category).
    extraction: bool | None = None


def category_change(
    categories: dict, before: str, after: str, icon: str, services: list[dict]
) -> CategoryChange:
    """What changes when the category goes from ``before`` to ``after``, given the icon and
    the service rows shown (``{service, port, protocol, ...}``, empty rows left out)."""
    previous = categories.get(before) or categories.get("")
    values = categories.get(after)
    if not previous or not values:
        return CategoryChange()
    change = CategoryChange()
    if values["config_extraction"] is False:
        change.extraction = False
    elif previous["config_extraction"] is False:
        change.extraction = values["config_extraction"]
    if icon == str(previous["netmap_type"]) and icon != str(values["netmap_type"]):
        change.icon = str(values["netmap_type"])
    if _same_services(services, previous["services"]) and not _same_services(
        services, values["services"]
    ):
        change.services = [dict(row) for row in values["services"]]
    return change


def note(kinds: dict, kind: str, count: int) -> str:
    """The note under the kind after a kind change, empty for a kind with no values."""
    if kind not in kinds:
        return ""
    if count:
        plural = "" if count == 1 else "s"
        return (
            f"{count} value{plural} filled from {kind}. "
            "A value you change is kept if you pick another kind."
        )
    return f"Nothing to fill from {kind}: the fields already hold its values or yours."


@dataclass
class Refill:
    """The outcome of a kind or category change."""

    #: Field -> new value (``config_extraction`` as a boolean).
    values: dict[str, Any] = field(default_factory=dict)
    #: The new service rows, or ``None`` to keep the posted ones.
    services: list[dict] | None = None
    #: The note under the kind (only after a kind change, see ``blocks``).
    note: str = ""
    #: The blocks of the page to swap: field names, ``services``, ``note``, ``state``.
    blocks: set[str] = field(default_factory=set)


def refill(
    *,
    kinds: dict,
    categories: dict,
    kind_before: str,
    kind: str,
    category_before: str,
    current: dict,
    services: list[dict],
    touched: set[str],
    is_new: bool,
) -> Refill:
    """Fill the form after the kind or the category changed.

    ``current`` holds the value shown by each field (the category included), ``services`` the
    non-empty service rows. The kind is applied first; when it moves the category (or the user
    did), the category then moves the icon, the services and the extraction.
    """
    result = Refill(blocks={STATE_BLOCK})
    changes = {}
    if kind != kind_before:
        changes = kind_change(kinds, kind_before, kind, current, touched, is_new)
        names = set(kinds.get(kind_before) or {}) | set(kinds.get(kind) or {})
        result.blocks |= names | {NOTE_BLOCK}
        result.note = note(kinds, kind, len(changes))
    category = str(changes.get("category", current.get("category", "")))
    if category != category_before:
        moved = category_change(
            categories, category_before, category, current.get("netmap_type", ""), services
        )
        if moved.icon is not None:
            result.values["netmap_type"] = moved.icon
        if moved.extraction is not None:
            result.values["config_extraction"] = moved.extraction
        result.services = moved.services
        result.blocks |= CATEGORY_BLOCKS
    if kind != kind_before and _icon_left_by_kind(kinds, kind_before, kind, current, touched):
        # The category owns the icon of the kinds that set none.
        defaults = categories.get(category) or categories.get("")
        if defaults:
            result.values["netmap_type"] = str(defaults["netmap_type"])
    result.values.update(changes)
    return result


def _icon_left_by_kind(
    kinds: dict, before: str, after: str, current: dict, touched: set[str]
) -> bool:
    """True when ``before`` set the icon shown, ``after`` (a known kind) sets none and the
    user did not pick the icon."""
    previous = kinds.get(before) or {}
    values = kinds.get(after)
    return (
        bool(values)
        and "netmap_type" in previous
        and "netmap_type" not in values
        and "netmap_type" not in touched
        and same(current.get("netmap_type"), previous["netmap_type"])
    )
