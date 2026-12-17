"""Template tags of the live log panel and the activity: badges, times, titles."""

from datetime import datetime
from zoneinfo import ZoneInfo

from django import template
from django.conf import settings
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import SafeString

from apps.core.templatetags.ui import ic
from apps.operations.models import Operation
from apps.operations.services import activity

register = template.Library()


@register.simple_tag
def result_badge(operation: Operation) -> SafeString:
    """Render the result badge of ``operation`` (Success, Partly failed, Failed, Running...)."""
    css, label = activity.result_badge(operation)
    return format_html('<span class="{}">{}</span>', css, label)


@register.filter
def op_duration(operation: Operation) -> str:
    """Return how long ``operation`` ran, as ``3 min 52 s``."""
    return activity.format_duration(activity.duration(operation))


@register.filter
def op_title(operation: Operation) -> str:
    """Return the one-line name of ``operation``."""
    return activity.operation_title(operation)


@register.filter
def op_failure(operation: Operation) -> str:
    """Return the error line of a failed ``operation``, unless its title already says it."""
    return activity.failure_detail(operation)


@register.filter
def op_user(operation: Operation) -> str:
    """Return who asked for ``operation`` (``Alice A.``), or ``system``.

    ``Alice A. via API token claude`` when it was asked through an API token.
    """
    return activity.operation_user_label(operation)


@register.simple_tag
def op_target(operation: Operation) -> SafeString:
    """Render what ``operation`` is about, with its icon (Activity page)."""
    icon, name = activity.target(operation)
    return format_html(
        '<div class="p2-entity ns-target">{}<span class="ns-mono" title="{}">{}</span></div>',
        ic(icon),
        name,
        name,
    )


@register.filter
def log_time(value: datetime | None) -> str:
    """Format the time of a log line in the display time zone: ``12:51:02``."""
    if value is None:
        return ""
    return f"{timezone.localtime(value, ZoneInfo(settings.DISPLAY_TIME_ZONE)):%H:%M:%S}"


@register.filter
def panel_title(operation: Operation) -> str:
    """Return the title of the progress panel of the lab page (``Starting the lab``)."""
    return activity.panel_title(operation)


@register.filter
def local_time(value: datetime | None) -> str:
    """Format a time of day in the display time zone: ``12:51``."""
    if value is None:
        return ""
    return f"{timezone.localtime(value, ZoneInfo(settings.DISPLAY_TIME_ZONE)):%H:%M}"
