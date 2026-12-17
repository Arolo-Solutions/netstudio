"""Template tags of the lab pages: the state badge of a lab."""

from django import template
from django.utils.html import format_html
from django.utils.safestring import SafeString

from apps.core.templatetags.ui import badge
from apps.labs.models import Lab

register = template.Library()


@register.simple_tag
def lab_badge(lab: Lab) -> SafeString:
    """Render the state badge of ``lab``: ``Unknown`` while its host is offline."""
    if lab.host_unreachable:
        return format_html(
            '<span class="badge--gray" title="Host {} is offline. Last known state: {}.">'
            "Unknown</span>",
            lab.host.name,
            lab.get_state_display().lower(),
        )
    return badge(lab.state)
