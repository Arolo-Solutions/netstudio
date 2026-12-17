"""Tests of the ``ui`` template tags and of the rail menu."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from django.template import Context, Template, TemplateSyntaxError
from django.test import RequestFactory, SimpleTestCase
from django.urls import resolve
from django.utils import timezone

from apps.core.menu import build_menu
from apps.core.templatetags.ui import (
    ago,
    clock_time,
    day_time,
    initials,
    local_date,
    local_datetime,
)


class IconTagTests(SimpleTestCase):
    """``{% ic %}`` points at a sprite symbol."""

    def render(self, source: str) -> str:
        """Render ``source`` with the ``ui`` library loaded."""
        return Template("{% load ui %}" + source).render(Context())

    def test_icon(self) -> None:
        """The name is used with or without the ``i-`` prefix, with extra classes."""
        expected = '<svg class="ic" aria-hidden="true"><use href="#i-flask"/></svg>'
        self.assertEqual(self.render('{% ic "flask" %}'), expected)
        self.assertEqual(self.render('{% ic "i-flask" %}'), expected)
        self.assertEqual(
            self.render('{% ic "sort" "caret" %}'),
            '<svg class="ic caret" aria-hidden="true"><use href="#i-sort"/></svg>',
        )

    def test_invalid_name(self) -> None:
        """A name that is not a plain icon id is refused."""
        with self.assertRaises(TemplateSyntaxError):
            self.render('{% ic "x\\" onload=\\"y" %}')

    def test_initials(self) -> None:
        """Initials come from the names, else from the username."""
        named = SimpleNamespace(first_name="alice", last_name="martin", get_username=lambda: "x")
        bare = SimpleNamespace(first_name="", last_name="", get_username=lambda: "bob")
        self.assertEqual(initials(named), "AM")
        self.assertEqual(initials(bare), "BO")


class MenuTests(SimpleTestCase):
    """The rail menu resolves its links and marks the current one."""

    def test_menu(self) -> None:
        """On ``/`` Labs is active; routes that do not exist yet have no URL."""
        request = RequestFactory().get("/")
        # A superuser counts as an administrator without a database lookup.
        request.user = SimpleNamespace(is_authenticated=True, is_superuser=True)
        request.resolver_match = resolve("/")
        items = {item["key"]: item for group in build_menu(request) for item in group["items"]}
        self.assertEqual(items["labs"]["url"], "/")
        self.assertTrue(items["labs"]["active"])
        self.assertEqual(items["hosts"]["url"], "/hosts/")
        self.assertFalse(items["hosts"]["active"])
        self.assertEqual(items["images"]["url"], "/images/")
        self.assertEqual(items["templates"]["url"], "/templates/")
        self.assertEqual(
            list(items),
            ["labs", "hosts", "images", "templates", "packs", "teams", "activity", "settings"],
        )
        # Only Labs has a counter; it is lazy, no query until the rail renders it.
        self.assertTrue(callable(items["labs"]["count"]))
        self.assertIsNone(items["hosts"]["count"])


class BadgeAndDateTests(SimpleTestCase):
    """``{% badge %}``, ``|local_datetime``, ``|local_date``, ``|day_time`` and ``|ago``."""

    def test_badge(self) -> None:
        """Known states get their colour and label; unknown ones a gray badge, escaped."""
        render = IconTagTests().render
        self.assertEqual(render('{% badge "online" %}'), '<span class="badge--green">Online</span>')
        unknown = Template("{% load ui %}{% badge state %}").render(Context({"state": "<b>"}))
        self.assertEqual(unknown, '<span class="badge--gray">&lt;b&gt;</span>')

    def test_local_datetime(self) -> None:
        """Shown in the display time zone (Europe/Paris, UTC+2 in October 2026)."""
        value = datetime(2026, 10, 21, 12, 32, tzinfo=UTC)
        self.assertEqual(local_datetime(value), "21 Oct 2026, 14:32")
        self.assertEqual(local_datetime(None), "")

    def test_local_date(self) -> None:
        """The date in the display time zone: 23:30 UTC is already the next day in Paris."""
        self.assertEqual(local_date(datetime(2026, 10, 21, 23, 30, tzinfo=UTC)), "22 Oct 2026")
        self.assertEqual(local_date(None), "")

    def test_ago(self) -> None:
        """Seconds, minutes, hours, then the date; ``never`` for no value."""
        now = timezone.now()
        self.assertEqual(ago(None), "never")
        self.assertEqual(ago(now), "just now")
        self.assertEqual(ago(now - timedelta(seconds=12)), "12 s ago")
        self.assertEqual(ago(now - timedelta(minutes=5, seconds=3)), "5 min ago")
        self.assertEqual(ago(now - timedelta(hours=3)), "3 h ago")
        self.assertRegex(ago(now - timedelta(days=3)), r"^\d+ \w{3} \d{4}, \d\d:\d\d$")

    def test_clock_time(self) -> None:
        """The time alone today (the "since" of a booting node), else with the day."""
        now = datetime(2026, 10, 23, 10, 0, tzinfo=UTC)  # 12:00 in Paris
        with mock.patch("apps.core.templatetags.ui.timezone.now", return_value=now):
            self.assertEqual(clock_time(None), "")
            self.assertEqual(clock_time(datetime(2026, 10, 23, 7, 2, tzinfo=UTC)), "09:02")
            self.assertEqual(clock_time(datetime(2026, 10, 22, 6, 0, tzinfo=UTC)), "22 Oct, 08:00")

    def test_day_time(self) -> None:
        """Today with the time, yesterday, then the date, by day in the display time zone."""
        now = datetime(2026, 10, 23, 10, 0, tzinfo=UTC)  # 12:00 in Paris
        with mock.patch("apps.core.templatetags.ui.timezone.now", return_value=now):
            self.assertEqual(day_time(None), "never")
            self.assertEqual(day_time(datetime(2026, 10, 23, 7, 2, tzinfo=UTC)), "today, 09:02")
            # 22:30 UTC on the 22nd is already the 23rd in Paris.
            self.assertEqual(day_time(datetime(2026, 10, 22, 22, 30, tzinfo=UTC)), "today, 00:30")
            self.assertEqual(day_time(datetime(2026, 10, 22, 6, 0, tzinfo=UTC)), "yesterday")
            self.assertEqual(day_time(datetime(2026, 10, 17, 8, 0, tzinfo=UTC)), "17 Oct 2026")


class ModalTagTests(SimpleTestCase):
    """``{% modal %}`` and ``{% modal_header %}``: the shared shell of the dialogs."""

    def render(self, source: str, **context) -> str:
        """Render ``source`` with the ``ui`` library loaded."""
        return Template("{% load ui %}" + source).render(Context(context))

    def test_shell_and_header(self) -> None:
        """The overlay, the dialog labelled by its title, the header, then the content."""
        html = self.render(
            '{% modal "m-stop" wide=True %}<form>{% modal_header "stop" tone="amber" %}'
            "Stop {{ name }}{% modal_sub %}Running{% endmodal_header %}"
            '<div class="modal-body">body</div></form>{% endmodal %}',
            name="<lab>",
        )
        self.assertEqual(
            html,
            '<div class="ar-overlay ns-modal" id="m-stop"><div class="modal-content ns-wide"'
            ' role="dialog" aria-modal="true" aria-labelledby="m-stop-title"><form>'
            '<div class="modal-header"><span class="modal-icon modal-icon--amber">'
            '<svg class="ic" aria-hidden="true"><use href="#i-stop"/></svg></span>'
            '<div class="modal-titles"><h5 class="modal-title" id="m-stop-title">'
            'Stop &lt;lab&gt;</h5><p class="sub">Running</p></div></div>'
            '<div class="modal-body">body</div></form></div></div>',
        )

    def test_options(self) -> None:
        """Extra classes and attributes; a title id of its own labels the dialog."""
        html = self.render(
            '{% modal "m-term" cls="x" overlay="y" attrs="data-static" %}'
            '{% modal_header "terminal" title_id="t1" sub_cls="ns-mono" %}T'
            "{% modal_sub %}S{% endmodal_header %}{% endmodal %}"
        )
        self.assertIn('<div class="ar-overlay ns-modal y" id="m-term" data-static>', html)
        self.assertIn('class="modal-content x" role="dialog" aria-modal="true"', html)
        self.assertIn('aria-labelledby="t1"', html)
        self.assertIn('<h5 class="modal-title" id="t1">T</h5><p class="sub ns-mono">S</p>', html)

    def test_empty_subtitle_left_out(self) -> None:
        """A subtitle that renders empty (a false condition) leaves no empty paragraph."""
        html = self.render(
            '{% modal "m" %}{% modal_header "x" %}T{% modal_sub %}{% if no %}S{% endif %}'
            "{% endmodal_header %}{% endmodal %}"
        )
        self.assertNotIn('class="sub"', html)

    def test_unknown_option(self) -> None:
        """An unknown option is a syntax error."""
        with self.assertRaises(TemplateSyntaxError):
            self.render('{% modal "m" size="lg" %}{% endmodal %}')
        with self.assertRaises(TemplateSyntaxError):
            self.render(
                '{% modal "m" %}{% modal_header "x" wide=True %}T{% endmodal_header %}'
                "{% endmodal %}"
            )
