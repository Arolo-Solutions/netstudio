"""Tests of the advanced select rendered by the server (apps.core.advanced_select, widgets)."""

from django import forms
from django.template import Context, Template
from django.test import SimpleTestCase

from apps.core.advanced_select import render_advanced, widget_context
from apps.core.widgets import AdvancedSelect, AdvancedSelectMultiple


class _Form(forms.Form):
    """A form with one single and one multiple advanced select."""

    one = forms.ChoiceField(
        choices=[("a", "A"), ("b", "B")],
        widget=AdvancedSelect(attrs={"class": "form-select ns-mono"}, search="Search a host..."),
    )
    many = forms.MultipleChoiceField(
        choices=[("Users", [("u1", "Ann"), ("u2", "Bob")]), ("Teams", [("t1", "Ops")])],
        required=False,
        widget=AdvancedSelectMultiple(placeholder="Add users"),
    )


class WidgetTests(SimpleTestCase):
    """Django widgets: the native select inside the widget the server renders."""

    def test_single(self) -> None:
        """Trigger with the option shown, rows, search hint, native select kept."""
        html = str(_Form(initial={"one": "b"})["one"])
        self.assertIn("data-as", html)
        self.assertIn('<span class="as-text">B</span>', html)
        self.assertIn('placeholder="Search a host..."', html)
        self.assertIn('<select name="one" class="form-select ns-mono"', html)
        self.assertIn('data-value="b" data-search="b " aria-selected="true"', html)
        self.assertIn("as-trigger ns-mono", html)

    def test_multiple(self) -> None:
        """A chip per option, hidden unless chosen; groups as heading rows; placeholder."""
        html = str(_Form(initial={"many": ["u2"]})["many"])
        self.assertIn('class="advanced-select as-multiple"', html)
        # The removable tags of the design book, a check box per row.
        self.assertIn('<span class="tag as-chip" hidden data-value="u1" title="Ann">', html)
        self.assertIn('<span class="tag as-chip" data-value="u2" title="Bob">', html)
        self.assertIn('class="x as-chip-remove" aria-label="Remove Bob"', html)
        self.assertEqual(html.count('<span class="as-check" aria-hidden="true">'), 3)
        # The field is the search box: no button and no second search box in the panel.
        self.assertIn('<input type="search" class="form-control as-trigger as-input"', html)
        self.assertNotIn('<button type="button" class="form-control as-trigger', html)
        self.assertNotIn('class="as-search"', html)
        self.assertIn('data-group="Users">Users</li>', html)
        self.assertIn('data-group="Teams">Teams</li>', html)
        self.assertIn('placeholder="Add users" data-search-placeholder="Type to filter..."', html)
        self.assertIn('aria-multiselectable="true"', html)

    def test_values(self) -> None:
        """The native select posts: a list, as the checkboxes it replaces."""
        form = _Form({"one": "b", "many": ["u1", "t1"]})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["many"], ["u1", "t1"])


class RenderTests(SimpleTestCase):
    """``render_advanced`` on selects written in templates."""

    def test_escaped_meta_state_disabled(self) -> None:
        """Labels are escaped; meta, state dot, disabled and invalid show."""
        html = render_advanced(
            '<select name="x" id="x" class="form-select is-invalid" aria-label="Host">'
            '<option value="1" data-meta="Cisco · N9Kv" data-state="success">n9k &lt;b&gt;</option>'
            '<option value="2" disabled data-state="nope">old</option></select>'
        )
        self.assertIn("n9k &lt;b&gt;", html)
        self.assertNotIn("<b>", html)
        self.assertIn('<small class="as-meta">Cisco · N9Kv</small>', html)
        self.assertIn('<span class="as-dot bg-success"></span>', html)
        self.assertNotIn("bg-nope", html)
        self.assertIn("is-disabled pld-disabled", html)
        self.assertIn('id="x-trigger"', html)
        self.assertIn('aria-label="Host"', html)
        self.assertIn("advanced-select is-invalid", html)

    def test_first_option_shown_when_none_selected(self) -> None:
        """As the browser, a single select shows its first option."""
        context = widget_context('<select name="s"><option value="a">A</option></select>')
        self.assertEqual(context["text"], "A")

    def test_not_a_select(self) -> None:
        """Anything else is left as it is."""
        self.assertEqual(render_advanced("<input name='x'>"), "<input name='x'>")

    def test_template_tag(self) -> None:
        """``{% advanced_select %}`` keeps the select written and its htmx attributes."""
        html = Template(
            "{% load ui %}{% advanced_select %}<select name='node' hx-get='/x' "
            "data-search-placeholder='Search a node...'><option value='1'>r1</option>"
            "</select>{% endadvanced_select %}"
        ).render(Context())
        self.assertIn("hx-get='/x'", html)
        self.assertIn('placeholder="Search a node..."', html)
        self.assertIn('<span class="as-text">r1</span>', html)
