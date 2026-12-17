"""Template filters of the catalog pages."""

import re

from django import template
from django.utils.html import escape, json_script
from django.utils.safestring import SafeString, mark_safe

from apps.catalog.models import Template
from apps.catalog.services import icons, pack_sources

register = template.Library()

_REF_BREAK = re.compile(r"([/:])")


@register.filter
def image_ref(reference: str) -> SafeString:
    """Escape an image reference and let it wrap after ``/`` and ``:``.

    The table cell keeps the parts whole: ``ceos:`` then ``4.34.1F``, never a few characters
    per line.
    """
    return mark_safe(_REF_BREAK.sub(r"\1<wbr>", escape(reference)))  # noqa: S308 (escaped above)


@register.simple_tag
def template_icons() -> SafeString:
    """The NetMap icons NetStudio adds, ``{"<name>": "<svg ...>"}``, as the JSON script
    ``template-icons`` that ``static/js/template-icons.js`` registers in NetMap: the built-in
    stack icons (``stack-<logo>``, ``stack-database``, ``stack-pc``) and the custom icons of
    the templates (``tpl-<slug>``).

    The template SVGs were cleaned at upload (``apps.catalog.services.icons``).
    """
    found = Template.objects.exclude(icon_svg="").values_list("slug", "icon_svg")
    registered = dict(icons.builtin_icons())
    registered.update({icons.register_name(slug): svg for slug, svg in found})
    return json_script(registered, "template-icons")


@register.inclusion_tag("pack/partials/source_auth_hint.html")
def source_auth_hint(form) -> dict:
    """The hint under "Authentication" of the source form, for the URL and auth of ``form``
    (``packs:source-auth-hint`` renders it again when they change)."""
    url = form["url"].value() or ""
    auth = form["auth"].value() or ""
    return {"hint": pack_sources.auth_hint(str(url), str(auth))}
