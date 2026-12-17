"""Filterable tables (apps/core/tables.py): query reading, sort, pages, links."""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase

from apps.core.tables import Column, Table

COLUMNS = (
    Column("name", "Name", sort="username"),
    Column("state", "State", sort="first_name", filter="state", all_label="All states"),
    Column("seen", "Last seen", sort=("last_login",)),
    Column("actions"),
)
ROWS = [SimpleNamespace(name=name, size=size) for name, size in (("b", 2), ("a", None), ("c", 1))]
LIST_COLUMNS = (
    Column("name", "Name", sort=lambda row: row.name),
    Column("size", "Size", sort=lambda row: row.size, css="p2-num"),
)


def table(query: str = "", headers: dict | None = None, **options) -> Table:
    request = RequestFactory().get(f"/things/{query}", headers=headers or {})
    options.setdefault("columns", COLUMNS)
    options.setdefault("default_sort", "name")
    return Table(request, id="things", **options)


class QueryTests(SimpleTestCase):
    def test_default_sort(self) -> None:
        t = table()
        self.assertEqual((t.sort_key, t.descending, t.sort), ("name", False, "name"))

    def test_descending_sort(self) -> None:
        t = table("?sort=-seen")
        self.assertEqual((t.sort_key, t.descending), ("seen", True))

    def test_bad_sort_falls_back_to_the_default(self) -> None:
        for value in ("nope", "-actions", "--name", ""):
            with self.subTest(value=value):
                self.assertEqual(table(f"?sort={value}").sort, "name")

    def test_filter_value_outside_the_choices_is_ignored(self) -> None:
        t = table("?state=bogus")
        t.set_choices("state", [("on", "On"), ("off", "Off")])
        self.assertEqual(t.value("state"), "")
        self.assertFalse(t.filtered)

    def test_filter_and_search_make_the_table_filtered(self) -> None:
        t = table("?state=on")
        t.set_choices("state", [("on", "On")])
        self.assertTrue(t.filtered)
        self.assertEqual(t.filters, {"state": "on", "q": ""})
        self.assertTrue(table("?q=%20x%20").filtered)
        self.assertEqual(table("?q=%20x%20").search, "x")
        self.assertFalse(table("?sort=-name&page=2").filtered)

    def test_extra_filter_counts(self) -> None:
        self.assertTrue(table(filters={"team": "3"}).filtered)
        self.assertFalse(table(filters={"team": ""}).filtered)

    def test_default_filter_value_is_not_a_filter(self) -> None:
        columns = (Column("when", "When", filter="period", default="7"),)
        t = table("?period=7", columns=columns)
        t.set_choices("period", [("7", "7 days"), ("all", "All")])
        self.assertFalse(t.filtered)
        self.assertFalse(t.headers[0].filter_active)
        t = table("?period=bogus", columns=columns)
        t.set_choices("period", [("7", "7 days"), ("all", "All")])
        self.assertEqual(t.value("period"), "7")
        t = table("?period=all", columns=columns)
        t.set_choices("period", [("7", "7 days"), ("all", "All")])
        self.assertTrue(t.filtered)


class LinkTests(SimpleTestCase):
    def test_query_string_drops_page_empty_values_and_default_sort(self) -> None:
        t = table("?q=x&state=&page=3&sort=name&tab=a")
        self.assertEqual(t.query_string(keep_page=False), "?q=x&tab=a")
        self.assertEqual(t.query_string(), "?q=x&page=3&tab=a")
        self.assertEqual(t.query_string(page=1), "?q=x&tab=a")
        self.assertEqual(t.query_string(q=None, keep_page=False), "?tab=a")

    def test_transient_parameters_are_never_written_back(self) -> None:
        t = table("?since=now&q=x", transient=("since",))
        self.assertEqual(t.current_url, "/things/?q=x")

    def test_sort_links_turn_the_order_of_the_sorted_column(self) -> None:
        t = table("?q=x&page=2")
        name, state, seen, actions = t.headers
        self.assertEqual(name.sorted, "ascending")
        self.assertEqual(name.sort_get, "/things/?q=x&sort=-name")
        self.assertEqual(state.sorted, "")
        self.assertEqual(state.sort_get, "/things/?q=x&sort=state")
        self.assertFalse(actions.sortable)
        descending = table("?sort=-name").headers[0]
        self.assertEqual(descending.sorted, "descending")
        self.assertEqual(descending.sort_get, "/things/")

    def test_page_url_and_url_differ_for_a_tab(self) -> None:
        t = table("?tab=labs&q=x", url="/things/tab/", page_url="/things/", keep=("tab",))
        header = t.headers[0]
        self.assertEqual(header.sort_get, "/things/tab/?tab=labs&q=x&sort=-name")
        self.assertEqual(header.sort_href, "/things/?tab=labs&q=x&sort=-name")
        self.assertEqual(t.clear_url, "/things/?tab=labs")

    def test_filter_header_choices(self) -> None:
        t = table("?state=on")
        t.set_choices("state", [("on", "On")])
        state = t.headers[1]
        self.assertEqual(state.choices, [("", "All states"), ("on", "On")])
        self.assertEqual(state.current, "on")
        self.assertTrue(state.filter_active)


class ListTests(SimpleTestCase):
    def test_sort_rows_puts_missing_values_last(self) -> None:
        t = table("?sort=size", columns=LIST_COLUMNS)
        self.assertEqual([row.name for row in t.sort_rows(ROWS)], ["c", "b", "a"])
        t = table("?sort=-size", columns=LIST_COLUMNS)
        self.assertEqual([row.name for row in t.sort_rows(ROWS)], ["b", "c", "a"])

    def test_paginate_a_list(self) -> None:
        rows = list(range(30))
        t = table("?page=2", page_size=25)
        self.assertEqual(t.paginate(rows), list(range(25, 30)))
        self.assertEqual([link.number for link in t.page_links], [1, 2])
        self.assertEqual(t.previous_link.get, "/things/")
        self.assertIsNone(t.next_link)

    def test_bad_page_gives_the_first_and_past_the_end_the_last(self) -> None:
        rows = list(range(30))
        self.assertEqual(table("?page=x").paginate(rows)[0], 0)
        self.assertEqual(table("?page=99").paginate(rows)[0], 25)


class OrderTests(TestCase):
    def test_order_a_queryset_with_empty_values_last(self) -> None:
        users = get_user_model().objects
        users.create(username="a", first_name="x")
        users.create(username="b", first_name="y", last_login="2026-01-01T00:00Z")
        users.create(username="c", first_name="z", last_login="2026-02-01T00:00Z")
        names = lambda t: list(t.order(users.all()).values_list("username", flat=True))  # noqa: E731
        self.assertEqual(names(table("?sort=seen")), ["b", "c", "a"])
        self.assertEqual(names(table("?sort=-seen")), ["c", "b", "a"])
        self.assertEqual(names(table("?sort=-name")), ["c", "b", "a"])


class RespondTests(SimpleTestCase):
    def test_push_only_when_the_url_changes(self) -> None:
        headers = {"HX-Request": "true", "HX-Current-URL": "http://testserver/things/?q=x"}
        same = table("?q=x", headers=headers).respond(_get(headers, "?q=x"), HttpResponse())
        self.assertNotIn("HX-Push-Url", same)
        changed = table("?q=y", headers=headers).respond(_get(headers, "?q=y"), HttpResponse())
        self.assertEqual(changed["HX-Push-Url"], "/things/?q=y")

    def test_no_push_outside_htmx(self) -> None:
        response = table("?q=y").respond(_get({}, "?q=y"), HttpResponse())
        self.assertNotIn("HX-Push-Url", response)

    def test_is_swap(self) -> None:
        request = _get({"HX-Request": "true", "HX-Target": "things"}, "")
        self.assertTrue(table().is_swap(request))
        self.assertFalse(table().is_swap(_get({"HX-Request": "true"}, "")))


def _get(headers: dict, query: str):
    return RequestFactory().get(f"/things/{query}", headers=headers)


class TemplateTests(SimpleTestCase):
    def test_head_draws_sort_links_aria_sort_and_filters(self) -> None:
        t = table("?sort=-seen&state=on")
        t.set_choices("state", [("on", "On")])
        html = render_to_string("tables/head.html", {"table": t})
        self.assertIn('aria-sort="descending"', html)
        self.assertEqual(html.count("aria-sort"), 1)
        self.assertIn('id="things-sort-name"', html)
        self.assertIn('name="sort" value="-seen" form="things-filters"', html)
        self.assertIn('id="things-filter-state"', html)
        self.assertIn(
            'name="state" value="on" class="dashboard-filter" form="things-filters"', html
        )
        self.assertIn("table-filter__toggle text-primary", html)
        self.assertIn('aria-label="Filter state (filtered)"', html)

    def test_filter_icon_stays_gray_on_the_default_value(self) -> None:
        html = render_to_string(
            "tables/filter.html",
            {
                "name": "period",
                "label": "when",
                "choices": [("7", "7")],
                "current": "7",
                "active": False,
            },
        )
        self.assertNotIn("text-primary", html)
        html = render_to_string(
            "tables/filter.html",
            {"name": "stack", "label": "stack", "choices": [("", "All")], "current": "x"},
        )
        self.assertIn("text-primary", html)

    def test_pager_keeps_the_query(self) -> None:
        t = table("?q=x&page=2", page_size=10)
        t.paginate(list(range(30)))
        html = render_to_string("tables/pager.html", {"table": t})
        self.assertIn("Showing 11 to 20 of 30", html)
        self.assertIn('hx-get="/things/?q=x&amp;page=3"', html)
        self.assertIn('hx-get="/things/?q=x"', html)
        self.assertIn('aria-current="page">2<', html)

    def test_no_pager_for_one_page(self) -> None:
        t = table()
        t.paginate([1, 2])
        self.assertNotIn("pager", render_to_string("tables/pager.html", {"table": t}))
