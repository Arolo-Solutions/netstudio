"""Filterable tables: one pattern for every list that can grow.

The server computes the HTML; htmx swaps one partial, the root of the table (``id``). The
state of the table lives in the query string, so a bookmark and a refresh keep it:

- ``q``: the free-text search (a field of the toolbar form);
- one parameter per column filter (``state``, ``host``...): a menu in the column header
  (``tables/filter.html``), its value in a hidden field of the toolbar form;
- ``sort``: the key of the sorted column, ``-key`` for descending (``tables/head.html``);
- ``page``: the page (``tables/pager.html``).

A view builds a ``Table`` from the request, narrows its rows (the app service keeps its
filters: the REST API and the MCP tools call it too), then calls ``order`` (or ``sort_rows``
for a list) and ``paginate``. The partial is answered when ``is_swap(request)``; ``respond``
puts the new URL in the browser history, unless nothing changed (a poll). A filter value
that is not one of the choices is ignored, as a bad sort or page is.

    table = Table(request, id="hosts-table", columns=HOST_COLUMNS, default_sort="name")
    table.set_choices("status", Host.Status.choices)
    hosts = table.paginate(table.order(service.hosts(table.filters)))
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

from django.core.paginator import Page, Paginator
from django.db.models import F, QuerySet
from django.http import HttpRequest, HttpResponse, QueryDict

from apps.core.htmx import is_htmx, page_query

#: Rows per page when the table does not say.
PAGE_SIZE = 25
#: Query parameters of the table state itself (not a filter).
SORT, PAGE, SEARCH = "sort", "page", "q"


@dataclass(frozen=True)
class Column:
    """A column of a table.

    ``sort``: the model fields the column sorts on (``"name"`` or a tuple), or a key function
    for a table of a list; ``None``: the column does not sort. ``filter``: the query parameter
    of its column filter; its choices are given at run time (``Table.set_choices``).
    ``all_label`` is the first choice of the filter (``All states``). ``css``: the class of the
    header cell (``p2-num``, ``p2-chev``). ``default``: the filter value that filters nothing
    (the Activity period), so the filter icon stays gray on it. ``all_choice``: False when
    every choice is a value (a period), without "All".
    """

    key: str
    label: str = ""
    sort: str | tuple[str, ...] | Callable[[Any], Any] | None = None
    filter: str = ""
    all_label: str = ""
    css: str = ""
    default: str = ""
    all_choice: bool = True

    @property
    def sort_fields(self) -> tuple[str, ...]:
        """The model fields of ``sort``, as a tuple (empty for a key function)."""
        if isinstance(self.sort, str):
            return (self.sort,)
        if isinstance(self.sort, tuple):
            return self.sort
        return ()


@dataclass
class Header:
    """What ``tables/head.html`` draws for one column."""

    column: Column
    sorted: str = ""  # "ascending", "descending" or ""
    sort_get: str = ""
    sort_href: str = ""
    choices: list[tuple[str, str]] = field(default_factory=list)
    current: str = ""

    @property
    def key(self) -> str:
        return self.column.key

    @property
    def label(self) -> str:
        return self.column.label

    @property
    def css(self) -> str:
        return self.column.css

    @property
    def sortable(self) -> bool:
        return self.column.sort is not None

    @property
    def filter(self) -> str:
        return self.column.filter

    @property
    def filter_active(self) -> bool:
        """True when the column filter narrows the rows (the icon turns blue)."""
        return bool(self.current) and self.current != self.column.default


@dataclass(frozen=True)
class PageLink:
    """One link of ``tables/pager.html``: a page number, or a gap (``…``)."""

    number: int | None
    get: str = ""
    href: str = ""
    current: bool = False


class Table:
    """The state of one table read from the query, and the links that change it.

    ``url``: where htmx asks for the table (the page itself by default); ``page_url``: what
    the browser shows (the page, which renders the table too when opened directly).
    ``keep``: parameters of the page, not of the table (the tab, the scope): kept by Clear
    filters. ``filters``: the filter parameters without a column (a toolbar select), as the
    app validated them, so that the empty state knows that filters hide the rows.
    ``transient``: parameters never written back in a link (``since`` of a poll).
    ``target`` and ``swap``: what the links swap, the table root by default; a table that is
    the whole body of a tab swaps the tab (``#tab-content``, ``innerHTML``).
    """

    def __init__(
        self,
        request: HttpRequest,
        *,
        id: str,  # noqa: A002 - the HTML id of the table root
        columns: Sequence[Column],
        default_sort: str = "",
        url: str = "",
        page_url: str = "",
        page_size: int = PAGE_SIZE,
        keep: Iterable[str] = (),
        filters: dict[str, str] | None = None,
        transient: Iterable[str] = (),
        search: str = SEARCH,
        target: str = "",
        swap: str = "outerHTML",
    ) -> None:
        self.id = id
        self.target = target or f"#{id}"
        self.swap = swap
        self.columns = list(columns)
        self.query: QueryDict = page_query(request)
        self.url = url or request.path
        self.page_url = page_url or self.url
        self.page_size = page_size
        self.keep = tuple(keep)
        self.extra_filters = dict(filters or {})
        self.transient = tuple(transient)
        self.search_param = search
        self.search = self.query.get(search, "").strip()
        self._choices: dict[str, list[tuple[str, str]]] = {}
        self.page: Page | None = None
        self.default_sort = default_sort
        self.sort_key, self.descending = self._read_sort(self.query.get(SORT, ""))
        if not self.sort_key:
            self.sort_key, self.descending = self._read_sort(default_sort)

    # -- state -------------------------------------------------------------------------

    @property
    def form(self) -> str:
        """The id of the toolbar form that holds the search and the filter fields."""
        return f"{self.id}-filters"

    def column(self, key: str) -> Column | None:
        """Return the column ``key``, or None."""
        return next((column for column in self.columns if column.key == key), None)

    def _read_sort(self, value: str) -> tuple[str, bool]:
        descending = value.startswith("-")
        key = value.removeprefix("-")
        column = self.column(key)
        if column is None or column.sort is None:
            return "", False
        return key, descending

    @property
    def sort(self) -> str:
        """The ``sort`` value of the current order (``-key`` for descending)."""
        if not self.sort_key:
            return ""
        return f"-{self.sort_key}" if self.descending else self.sort_key

    def set_choices(self, param: str, choices: Iterable[tuple[Any, Any]]) -> None:
        """Give the choices of the filter ``param`` (``[(value, label)]``, values as text).

        A value of the query that is not one of them is ignored.
        """
        self._choices[param] = [(str(value), str(label)) for value, label in choices]

    def value(self, param: str) -> str:
        """Return the value of the filter ``param`` when it is one of its choices, else ``""``.

        Without choices given, the value of the query as is.
        """
        value = self.query.get(param, "").strip()
        choices = self._choices.get(param)
        if choices is not None and value not in {choice for choice, _label in choices}:
            column = next((c for c in self.columns if c.filter == param), None)
            return column.default if column else ""
        return value

    @property
    def filters(self) -> dict[str, str]:
        """The values of the column filters and of the search (``q``), as read."""
        values = {
            column.filter: self.value(column.filter) for column in self.columns if column.filter
        }
        values[self.search_param] = self.search
        return values

    @property
    def filtered(self) -> bool:
        """True when the search or a filter hides rows: the empty state says "No ... matches"."""
        if self.search or any(self.extra_filters.values()):
            return True
        return any(
            self.value(column.filter) not in ("", column.default)
            for column in self.columns
            if column.filter
        )

    # -- rows --------------------------------------------------------------------------

    def order(self, rows: QuerySet) -> QuerySet:
        """Order the queryset ``rows`` by the sorted column, empty values last, then by id."""
        column = self.column(self.sort_key)
        if column is None or not column.sort_fields:
            return rows
        expressions = []
        for name in column.sort_fields:
            descending = name.startswith("-") != self.descending
            expression = F(name.removeprefix("-"))
            expressions.append(
                expression.desc(nulls_last=True) if descending else expression.asc(nulls_last=True)
            )
        return rows.order_by(*expressions, "-pk" if self.descending else "pk")

    def sort_rows(self, rows: Iterable[Any]) -> list[Any]:
        """Sort the list ``rows`` by the key function of the sorted column, ``None`` last."""
        rows = list(rows)
        column = self.column(self.sort_key)
        if column is None or not callable(column.sort):
            return rows
        key = column.sort
        present = [row for row in rows if key(row) is not None]
        missing = [row for row in rows if key(row) is None]
        present.sort(key=key, reverse=self.descending)
        return present + missing

    def paginate(self, rows: Sequence[Any] | QuerySet) -> list[Any]:
        """Return the rows of the page asked (the last one past the end, the first on a bad
        number); ``page`` and ``page_links`` then draw the pager."""
        self.page = Paginator(rows, self.page_size).get_page(self.query.get(PAGE))
        return list(self.page.object_list)

    # -- links -------------------------------------------------------------------------

    def _params(self, changes: dict[str, Any], keep_page: bool) -> list[tuple[str, str]]:
        params: dict[str, list[str]] = {}
        for key, values in self.query.lists():
            if key in self.transient or (key == PAGE and not keep_page):
                continue
            kept = [value for value in values if value != ""]
            if kept:
                params[key] = kept[-1:]
        for key, value in changes.items():
            if value in (None, ""):
                params.pop(key, None)
            else:
                params[key] = [str(value)]
        if params.get(SORT) == [self.default_sort]:
            params.pop(SORT)
        if params.get(PAGE) == ["1"]:
            params.pop(PAGE)
        return [(key, value) for key, values in params.items() for value in values]

    def query_string(self, keep_page: bool = True, **changes: Any) -> str:
        """Return the query of the table with ``changes`` (``None`` removes a parameter),
        ``?`` included, or ``""``. The page goes, unless ``keep_page`` or a page is given."""
        params = self._params(changes, keep_page or PAGE in changes)
        return f"?{urlencode(params)}" if params else ""

    @property
    def current_url(self) -> str:
        """The URL of the table as it is: what a poll or a refresh after an action asks."""
        return self.url + self.query_string()

    @property
    def push_url(self) -> str:
        """The URL of the page as it is, for the browser history."""
        return self.page_url + self.query_string()

    @property
    def clear_url(self) -> str:
        """The page without search, filters, sort or page: Clear filters."""
        params = [(key, self.query.get(key)) for key in self.keep if self.query.get(key)]
        return self.page_url + (f"?{urlencode(params)}" if params else "")

    @property
    def sort_input(self) -> str:
        """The value of the hidden ``sort`` field of the toolbar form (``""``: the default)."""
        return "" if self.sort == self.default_sort else self.sort

    @property
    def headers(self) -> list[Header]:
        """The header cells: sort link, ``aria-sort`` and column filter of each column."""
        headers = []
        for column in self.columns:
            header = Header(column=column)
            if column.sort is not None:
                on = column.key == self.sort_key
                if on:
                    header.sorted = "descending" if self.descending else "ascending"
                # A click on the sorted column turns its order; on another one sorts by it.
                target = column.key if (not on or self.descending) else f"-{column.key}"
                query = self.query_string(keep_page=False, sort=target)
                header.sort_get = self.url + query
                header.sort_href = self.page_url + query
            if column.filter:
                header.choices = [("", column.all_label or "All")] if column.all_choice else []
                header.choices += self._choices.get(column.filter, [])
                header.current = self.value(column.filter)
            headers.append(header)
        return headers

    @property
    def page_links(self) -> list[PageLink]:
        """The page numbers of the pager, ``…`` for the pages left out."""
        if self.page is None:
            return []
        links = []
        paginator = self.page.paginator
        for number in paginator.get_elided_page_range(self.page.number, on_each_side=2, on_ends=1):
            if number == paginator.ELLIPSIS:
                links.append(PageLink(number=None))
            else:
                links.append(self._page_link(number))
        return links

    def _page_link(self, number: int) -> PageLink:
        query = self.query_string(page=number)
        return PageLink(
            number=number,
            get=self.url + query,
            href=self.page_url + query,
            current=self.page is not None and number == self.page.number,
        )

    @property
    def previous_link(self) -> PageLink | None:
        if self.page is None or not self.page.has_previous():
            return None
        return self._page_link(self.page.previous_page_number())

    @property
    def next_link(self) -> PageLink | None:
        if self.page is None or not self.page.has_next():
            return None
        return self._page_link(self.page.next_page_number())

    # -- response ----------------------------------------------------------------------

    def is_swap(self, request: HttpRequest) -> bool:
        """True when htmx asks for this table alone (``HX-Target`` is its root)."""
        return is_htmx(request) and request.headers.get("HX-Target") == self.id

    def respond(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        """Put the URL of the table state in the browser history (``HX-Push-Url``) when it
        changed: a search, a filter, a sort or a page; a poll asks the same URL and adds no
        history entry."""
        if request.method != "GET" or not is_htmx(request):
            return response
        if not _same_url(self.push_url, request.headers.get("HX-Current-URL", "")):
            response["HX-Push-Url"] = self.push_url
        return response


def _same_url(local: str, current: str) -> bool:
    """Compare the path and the non-empty parameters of two URLs, in any order."""
    a, b = urlsplit(local), urlsplit(current)
    if a.path != b.path:
        return False
    return _params_of(a.query) == _params_of(b.query)


def _params_of(query: str) -> list[tuple[str, str]]:
    return sorted(
        (key, value) for key, values in QueryDict(query).lists() for value in values if value
    )
