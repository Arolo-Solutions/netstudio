"""Advanced select, rendered by the server.

The whole widget is HTML from ``core/widgets/advanced_select.html``: the native ``<select>``
(it carries the value, the ``change`` event and the htmx attributes, and is what the page shows
without JavaScript), a trigger with the label chosen, a panel with a search box and one row per
option (meta line, state dot, disabled, selected), and for a multiple select one chip per option,
hidden while it is not chosen. ``static/js/advanced-select.js`` only opens, filters and picks: it
never builds HTML.

``render_advanced(select_html)`` reads a rendered ``<select>`` (from a Django widget or from a
template, ``{% advanced_select %}``) and renders the widget around it, so a select keeps its
attributes. Read from the select:

- ``data-search-placeholder``: hint of the search box; ``data-placeholder``: trigger text with
  nothing chosen;
- per ``<option>``: ``data-meta`` (second line, searched too, "Cisco · N9Kv") and ``data-state``
  (``success``, ``danger``, ``secondary``: the dot of the design book), ``disabled``;
- ``<optgroup label>``: a heading row.
"""

import uuid
from html.parser import HTMLParser

from django.template.loader import render_to_string
from django.utils.safestring import SafeString, mark_safe

TEMPLATE = "core/widgets/advanced_select.html"
#: States a dot can take (design book, "Options marquées dans un advanced-select").
STATES = frozenset({"success", "danger", "secondary", "warning"})


class _SelectReader(HTMLParser):
    """The attributes of the first ``<select>`` and its options, in order."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__(convert_charrefs=True)
        self.attrs: dict | None = None
        self.options: list[dict] = []
        self._group = ""
        self._option: dict | None = None
        self._text: list[str] = []
        self._done = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        """Note the select, a group, an option."""
        if self._done:
            return
        values = dict(attrs)
        if tag == "select" and self.attrs is None:
            self.attrs = values
        elif tag == "optgroup":
            self._group = values.get("label") or ""
        elif tag == "option":
            self._close_option()
            state = values.get("data-state") or ""
            self._option = {
                "value": values.get("value"),
                "selected": "selected" in values,
                "disabled": "disabled" in values,
                "meta": values.get("data-meta") or "",
                "state": state if state in STATES else "",
                "group": self._group,
            }
            self._text = []

    def handle_endtag(self, tag: str) -> None:
        """Close an option, a group, the select."""
        if tag == "option":
            self._close_option()
        elif tag == "optgroup":
            self._close_option()
            self._group = ""
        elif tag == "select":
            self._close_option()
            self._done = True

    def handle_data(self, data: str) -> None:
        """Text of the open option."""
        if self._option is not None:
            self._text.append(data)

    def _close_option(self) -> None:
        """Store the open option (an option without ``value`` posts its text)."""
        if self._option is None:
            return
        label = " ".join("".join(self._text).split())
        option = self._option
        option["label"] = label
        if option["value"] is None:
            option["value"] = label
        self.options.append(option)
        self._option = None


def widget_context(select_html: str, *, search: str = "", placeholder: str = "") -> dict | None:
    """The context of the widget template for ``select_html``; None when it holds no select."""
    reader = _SelectReader()
    reader.feed(select_html)
    reader.close()
    attrs = reader.attrs
    if attrs is None:
        return None
    multiple = "multiple" in attrs
    classes = (attrs.get("class") or "").split()
    options = reader.options
    if multiple:
        # An empty value in a multiple select is its placeholder, not a choice.
        options = [option for option in options if option["value"] != ""]
    elif options and not any(option["selected"] for option in options):
        # As the browser: a single select with nothing marked shows its first option.
        options[0]["selected"] = True
    uid = attrs.get("id") or f"as-{uuid.uuid4().hex[:8]}"
    previous = None
    for index, option in enumerate(options):
        option["id"] = f"{uid}-opt-{index}"
        option["search"] = f"{option['label']} {option['meta']}".lower()
        option["heading"] = option["group"] if option["group"] != previous else ""
        previous = option["group"]
    chosen = next((o for o in options if o["selected"]), None)
    placeholder = attrs.get("data-placeholder") or placeholder or ("Add..." if multiple else "")
    text = "" if multiple or chosen is None else chosen["label"]
    return {
        "select": mark_safe(select_html),  # noqa: S308 (a select rendered by Django)
        "uid": uid,
        "multiple": multiple,
        "mono": "ns-mono" in classes,
        "invalid": "is-invalid" in classes,
        "disabled": "disabled" in attrs,
        "aria_label": attrs.get("aria-label") or "",
        "search": attrs.get("data-search-placeholder") or search or "Type to filter...",
        "placeholder": placeholder,
        "text": text,
        "options": options,
    }


def render_advanced(select_html: str, *, search: str = "", placeholder: str = "") -> SafeString:
    """Render the advanced select around ``select_html`` (unchanged when it holds no select)."""
    context = widget_context(select_html, search=search, placeholder=placeholder)
    if context is None:
        return mark_safe(select_html)  # noqa: S308 (rendered by a template)
    return mark_safe(render_to_string(TEMPLATE, {"as": context}))  # noqa: S308 (escaped)
