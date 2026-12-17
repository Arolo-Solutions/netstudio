"""Form widgets shared by the apps.

``AdvancedSelect`` and ``AdvancedSelectMultiple`` render a searchable list, all of it HTML from the
server (``apps.core.advanced_select``, chips for several values) around the native ``<select>``,
which carries the value: the page works without JavaScript. Use them for a list of 6 choices or
more, or one that grows with the data; a short fixed list stays a
``forms.Select``.
"""

from django import forms

from apps.core.advanced_select import render_advanced

#: Classes of a select field.
SELECT_CLASS = "form-select"


def _attrs(attrs: dict | None, search: str, placeholder: str) -> dict:
    """Attributes of the native select: the form-select class and the hints of the widget."""
    merged = {"class": SELECT_CLASS, **(attrs or {})}
    if search:
        merged["data-search-placeholder"] = search
    if placeholder:
        merged["data-placeholder"] = placeholder
    return merged


class AdvancedSelect(forms.Select):
    """A searchable single choice."""

    def __init__(self, attrs=None, choices=(), *, search: str = "", placeholder: str = "") -> None:
        """``search``: hint of the search box; ``placeholder``: trigger text with no choice."""
        super().__init__(_attrs(attrs, search, placeholder), choices)

    def render(self, name, value, attrs=None, renderer=None):
        """The native select, then the widget around it."""
        return render_advanced(super().render(name, value, attrs, renderer))


class AdvancedSelectMultiple(forms.SelectMultiple):
    """A searchable choice of several values, shown as chips."""

    def __init__(self, attrs=None, choices=(), *, search: str = "", placeholder: str = "") -> None:
        """``search``: hint of the search box; ``placeholder``: trigger text ("Add a user")."""
        super().__init__(_attrs(attrs, search, placeholder or "Add..."), choices)

    def render(self, name, value, attrs=None, renderer=None):
        """The native select, then the widget around it."""
        return render_advanced(super().render(name, value, attrs, renderer))
