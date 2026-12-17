"""UI template tags: icons from the SVG sprites, user initials, state badges and dates.

``{% icon_sprites %}`` inlines ``static/img/arolo-sprite.svg`` and
``static/img/netstudio-sprite.svg`` once, in ``base.html`` and ``base_error.html``, so that
``{% ic "name" %}`` can point at their symbols with ``<use href="#i-name">``.
"""

import re
from datetime import datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from django import template
from django.conf import settings
from django.contrib.staticfiles import finders
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import SafeString, mark_safe

from apps.core.advanced_select import render_advanced

register = template.Library()

SPRITES = ("img/arolo-sprite.svg", "img/netstudio-sprite.svg")

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_SVG_OPEN = re.compile(r"<svg\b")
_NAME = re.compile(r"^[a-z0-9-]+\Z")


@cache
def _sprite_markup() -> str:
    """Return the markup of every sprite, read once per process from the static files."""
    parts = []
    for path in SPRITES:
        found = finders.find(path)
        if not found:
            raise FileNotFoundError(f"Icon sprite not found in the static files: {path}")
        with open(found, encoding="utf-8") as handle:
            svg = _COMMENT.sub("", handle.read()).strip()
        # Hidden by .ns-sprite in app.css: no style attribute in templates.
        parts.append(_SVG_OPEN.sub('<svg class="ns-sprite" aria-hidden="true"', svg, count=1))
    return "\n".join(parts)


@register.simple_tag
def icon_sprites() -> SafeString:
    """Inline the icon sprites. Called once per page, right after ``<body>``."""
    # The sprites are vendored files from the design book (static/VENDORED.md), not user input.
    return mark_safe(_sprite_markup())


@register.simple_tag
def ic(name: str, css_class: str = "") -> SafeString:
    """Render the icon ``name`` (``"flask"`` or ``"i-flask"``) as ``<svg class="ic">``."""
    name = name.removeprefix("i-")
    if not _NAME.match(name):
        raise template.TemplateSyntaxError(f"Invalid icon name {name!r}")
    classes = f"ic {css_class}".strip()
    return format_html(
        '<svg class="{}" aria-hidden="true"><use href="#i-{}"/></svg>', classes, name
    )


@register.filter
def initials(user) -> str:
    """Return up to two initials for the avatar: first and last name, else the username."""
    first = (getattr(user, "first_name", "") or "").strip()
    last = (getattr(user, "last_name", "") or "").strip()
    if first or last:
        return (first[:1] + last[:1]).upper()
    username = user.get_username() if hasattr(user, "get_username") else str(user)
    return username[:2].upper()


# State badges: lab, node and host states. A state is a
# coloured or gray badge (the book's Draft is gray); ``badge--soft`` is kept for metadata (a tag,
# a count, a source), so one column never mixes the two cases.
BADGES: dict[str, tuple[str, str]] = {
    "draft": ("badge--gray", "Draft"),
    "deploying": ("badge--blue", "Deploying"),
    "running": ("badge--green", "Running"),
    "degraded": ("badge--amber", "Degraded"),
    "pausing": ("badge--blue", "Pausing"),
    "paused": ("badge--amber", "Paused"),
    "resuming": ("badge--blue", "Resuming"),
    "stopping": ("badge--blue", "Stopping"),
    "stopped": ("badge--gray", "Stopped"),
    "failed": ("badge--rose", "Failed"),
    "online": ("badge--green", "Online"),
    "offline": ("badge--rose", "Offline"),
    "error": ("badge--rose", "Error"),
    "maintenance": ("badge--amber", "Maintenance"),
    "pending": ("badge--gray", "Pending"),
    "exited": ("badge--rose", "Exited"),
    "created": ("badge--gray", "Not deployed"),
    # Node readiness: Docker health starting or unhealthy, then SSH.
    "booting": ("badge--blue", "Booting"),
    "ready": ("badge--green", "Ready"),
}


@register.simple_tag
def badge(state: str) -> SafeString:
    """Render the badge of a lab, node or host ``state``."""
    css, label = BADGES.get(str(state), ("badge--gray", str(state)))
    return format_html('<span class="{}">{}</span>', css, label)


def _display(value: datetime) -> datetime:
    """Return ``value`` in the display time zone."""
    return timezone.localtime(value, ZoneInfo(settings.DISPLAY_TIME_ZONE))


@register.filter
def local_datetime(value: datetime | None) -> str:
    """Format a date and time in the display time zone: ``21 Oct 2026, 14:32``."""
    if not value:
        return ""
    return f"{_display(value):%-d %b %Y, %H:%M}"


@register.filter
def local_date(value: datetime | None) -> str:
    """Format a date in the display time zone: ``21 Oct 2026``."""
    if not value:
        return ""
    return f"{_display(value):%-d %b %Y}"


@register.filter
def day_time(value: datetime | None) -> str:
    """Format a past time by day, in the display time zone.

    ``today, 09:02``, ``yesterday``, else ``17 Oct 2026``; ``never`` for no value.
    """
    if not value:
        return "never"
    day = _display(value).date()
    today = _display(timezone.now()).date()
    if day == today:
        return f"today, {_display(value):%H:%M}"
    if day == today - timedelta(days=1):
        return "yesterday"
    return f"{_display(value):%-d %b %Y}"


@register.filter
def clock_time(value: datetime | None) -> str:
    """Format a recent time in the display time zone: ``14:02`` today, else ``2 Nov, 14:02``."""
    if not value:
        return ""
    shown = _display(value)
    if shown.date() == _display(timezone.now()).date():
        return f"{shown:%H:%M}"
    return f"{shown:%-d %b, %H:%M}"


@register.filter
def ago(value: datetime | None) -> str:
    """Format a past time as ``just now``, ``12 s ago``, ``5 min ago``, ``3 h ago``, else a date."""
    if not value:
        return "never"
    seconds = max(0, int((timezone.now() - value).total_seconds()))
    if seconds < 5:
        return "just now"
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return local_datetime(value)


class _AdvancedSelectNode(template.Node):
    """Renders its content, a ``<select>``, as an advanced select."""

    def __init__(self, nodelist) -> None:
        """Keep the content."""
        self.nodelist = nodelist

    def render(self, context) -> str:
        """The select written in the template, with the widget around it."""
        return render_advanced(self.nodelist.render(context))


@register.tag
def advanced_select(parser, token) -> _AdvancedSelectNode:
    """``{% advanced_select %}<select ...>...</select>{% endadvanced_select %}``: a select
    written in a template becomes an advanced select rendered by the server
    (``apps.core.advanced_select``); its attributes and options stay as written."""
    nodelist = parser.parse(("endadvanced_select",))
    parser.delete_first_token()
    return _AdvancedSelectNode(nodelist)


#: Options of ``{% modal %}`` and ``{% modal_header %}``.
_MODAL_OPTIONS = ("wide", "cls", "overlay", "attrs")
_HEADER_OPTIONS = ("tone", "title_id", "sub_cls")


def _options(bits, parser, allowed, tag):
    """Parse the ``key=value`` options of a dialog tag, refusing unknown ones."""
    count = len(bits)  # token_kwargs consumes the list
    options = template.base.token_kwargs(bits, parser)
    if set(options) - set(allowed) or len(options) != count:
        raise template.TemplateSyntaxError(f"{{% {tag} %}}: unknown option in {bits}.")
    return options


class _ModalNode(template.Node):
    """Renders the overlay and the dialog around the content written in the template."""

    def __init__(self, dialog_id, options, body) -> None:
        """Keep the id, the options and the content."""
        self.dialog_id = dialog_id
        self.options = options
        self.body = body

    def render(self, context) -> str:
        """The overlay, the dialog labelled by its title, then the content."""
        opt = {key: value.resolve(context) for key, value in self.options.items()}
        dialog_id = str(self.dialog_id.resolve(context))
        overlay = " ".join(filter(None, ("ar-overlay ns-modal", opt.get("overlay"))))
        content = " ".join(
            filter(None, ("modal-content", "ns-wide" if opt.get("wide") else "", opt.get("cls")))
        )
        attrs = mark_safe(f" {opt['attrs']}") if opt.get("attrs") else ""
        # The header writes the id of its title here, so the dialog is labelled by it.
        dialog = {"id": dialog_id, "title_id": f"{dialog_id}-title"}
        with context.push(modal=dialog):
            body = self.body.render(context)
        title_id = dialog["title_id"]
        return format_html(
            '<div class="{}" id="{}"{}><div class="{}" role="dialog" aria-modal="true"'
            ' aria-labelledby="{}">{}</div></div>',
            overlay,
            dialog_id,
            attrs,
            content,
            title_id,
            mark_safe(body),
        )


class _ModalHeaderNode(template.Node):
    """Renders the header of a dialog: its icon, its title and its subtitle."""

    def __init__(self, icon, options, title, sub) -> None:
        """Keep the icon, the options and the two parts."""
        self.icon = icon
        self.options = options
        self.title = title
        self.sub = sub

    def render(self, context) -> str:
        """The icon in its tone, the title (the label of the dialog) and the subtitle if any."""
        opt = {key: value.resolve(context) for key, value in self.options.items()}
        dialog = context.get("modal") or {}
        title_id = str(opt.get("title_id") or dialog.get("title_id") or "")
        if dialog:
            dialog["title_id"] = title_id
        tone = opt.get("tone")
        sub = self.sub.render(context) if self.sub is not None else ""
        sub_html = ""
        if sub.strip():
            sub_cls = " ".join(filter(None, ("sub", opt.get("sub_cls"))))
            sub_html = format_html('<p class="{}">{}</p>', sub_cls, mark_safe(sub))
        return format_html(
            '<div class="modal-header"><span class="modal-icon{}">{}</span>'
            '<div class="modal-titles"><h5 class="modal-title" id="{}">{}</h5>{}</div></div>',
            f" modal-icon--{tone}" if tone else "",
            ic(str(self.icon.resolve(context))),
            title_id,
            mark_safe(self.title.render(context)),
            sub_html,
        )


@register.tag
def modal(parser, token) -> _ModalNode:
    """The shell of a dialog (the book's modal), shared by every ``*_modal.html``::

        {% modal "m-stop" wide=True %}<form ...>
          {% modal_header "stop" tone="amber" %}Stop {{ lab.name }}
          {% modal_sub %}Running for 2 h{% endmodal_header %}
          <div class="modal-body">...</div><div class="modal-footer">...</div>
        </form>{% endmodal %}

    Options: ``wide``, ``cls`` (more classes of the dialog), ``overlay`` (more classes of the
    overlay) and ``attrs`` (raw attributes of the overlay, such as ``data-static``). The dialog
    is labelled by the title of its ``{% modal_header %}``, ``<id>-title``.
    """
    bits = token.split_contents()
    if len(bits) < 2:
        raise template.TemplateSyntaxError("{% modal %} needs the id of the dialog.")
    dialog_id = parser.compile_filter(bits[1])
    options = _options(bits[2:], parser, _MODAL_OPTIONS, "modal")
    body = parser.parse(("endmodal",))
    parser.delete_first_token()
    return _ModalNode(dialog_id, options, body)


@register.tag
def modal_header(parser, token) -> _ModalHeaderNode:
    """The header of a dialog, inside ``{% modal %}`` (in its form or not)::

        {% modal_header "trash" tone="rose" %}Delete {{ team.name }}?
        {% modal_sub %}...{% endmodal_header %}

    The first argument is the sprite name of the icon. Options: ``tone`` (``rose``,
    ``amber``...), ``title_id`` (default ``<dialog id>-title``) and ``sub_cls``. An empty
    subtitle is left out.
    """
    bits = token.split_contents()
    if len(bits) < 2:
        raise template.TemplateSyntaxError("{% modal_header %} needs the name of an icon.")
    icon = parser.compile_filter(bits[1])
    options = _options(bits[2:], parser, _HEADER_OPTIONS, "modal_header")
    title = parser.parse(("modal_sub", "endmodal_header"))
    sub = None
    if parser.next_token().contents == "modal_sub":
        sub = parser.parse(("endmodal_header",))
        parser.delete_first_token()
    return _ModalHeaderNode(icon, options, title, sub)


@register.simple_tag
def edition_lab_menu() -> tuple[str, ...]:
    """Return the templates the edition adds to the More menu of a lab."""
    return settings.EDITION.lab_menu


@register.simple_tag
def edition_panels(page: str) -> tuple[str, ...]:
    """Return the templates the edition adds to the side of a page: ``host`` or ``lab`` (their
    settings), ``template``; or to the dialog ``new-lab``; or at the top of ``activity``."""
    edition = settings.EDITION
    return {
        "activity": edition.activity_tabs,
        "host": edition.host_panels,
        "lab": edition.lab_panels,
        "new-lab": edition.new_lab_fields,
        "template": edition.template_panels,
    }[page]
