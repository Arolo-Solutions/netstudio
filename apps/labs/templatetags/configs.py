"""Template filters of the Configurations tab."""

from django import template
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString

register = template.Library()


def _line_class(line: str) -> str:
    """Return the CSS class of one unified diff line: hunk, added, removed or context."""
    if line.startswith("@@"):
        return "hunk"
    if line.startswith("+"):
        return "add"
    if line.startswith("-"):
        return "del"
    return ""


@register.filter
def diff_markup(lines: list[str]) -> SafeString:
    """Render unified diff ``lines`` (``difflib``) as the ``.lab-diff`` rows of the Configurations
    tab.

    The ``---`` / ``+++`` file headers are left out: the Compare panel names both versions.
    """
    body = [line for line in lines if not line.startswith(("--- ", "+++ "))]
    if not body:
        return format_html(
            '<div class="lab-diff"><div class="ns-muted">{}</div></div>', "Same content."
        )
    rows = format_html_join(
        "", '<div class="{}">{}</div>', ((_line_class(line), line or " ") for line in body)
    )
    return format_html('<div class="lab-diff">{}</div>', rows)
