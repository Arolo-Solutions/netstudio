"""Server time of the list, detail and map pages (``manage.py measure_pages``).


The pages are asked in process through the Django test client: the time measured is the one
of the server (middleware, view, queries, template), without network or browser.
"""

import statistics
import time
from dataclasses import dataclass

from django.conf import settings
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.hosts.models import Host
from apps.labs.models import Lab

#: List pages: label and URL name.
LIST_PAGES = [
    ("labs list", "core:home"),
    ("hosts list", "hosts:list"),
    ("images list", "images:list"),
    ("templates list", "templates:list"),
    ("activity", "operations:activity"),
]

#: Pages measured on every host: label, URL name and query string.
HOST_PAGES = [
    ("host page", "hosts:detail", ""),
]

#: Pages measured on every lab: label, URL name and query string. The Map tab is the page a
#: lab opens on (there is no Overview tab); the Activity tab shows the operation history.
LAB_PAGES = [
    ("lab map tab", "labs:detail", "?tab=map"),
    ("lab activity", "labs:detail", "?tab=activity"),
    ("map.json", "labs:map", ""),
    ("map-state.json", "labs:map-state", ""),
]


class PageError(Exception):
    """A measured page did not answer 200."""


@dataclass(frozen=True)
class PageResult:
    """The timings of one page over all its URLs (one URL, or one per lab).

    ``median_ms`` is the median of the slowest URL (the worst lab), ``max_ms`` the slowest
    single request, ``queries`` the most SQL queries of one request.
    """

    page: str
    urls: int
    median_ms: float
    max_ms: float
    queries: int
    worst_url: str


def _host_header() -> str:
    """A host name the settings accept (the test client sends ``testserver`` by default)."""
    for host in settings.ALLOWED_HOSTS:
        if host and host != "*" and not host.startswith("."):
            return host
    return "localhost"


def _time_url(client: Client, url: str, runs: int) -> tuple[list[float], int]:
    """Request ``url`` once to warm up, then ``runs`` times: the times in ms, the query count."""
    response = client.get(url)
    if response.status_code != 200:
        raise PageError(f"GET {url} answered {response.status_code}")
    times = []
    queries = 0
    for _ in range(runs):
        with CaptureQueriesContext(connection) as captured:
            start = time.perf_counter()
            client.get(url)
            times.append((time.perf_counter() - start) * 1000)
        queries = max(queries, len(captured))
    return times, queries


def _page_result(page: str, client: Client, urls: list[str], runs: int) -> PageResult:
    """Measure every URL of one page and keep the worst one."""
    worst_url, worst_median, slowest, queries = "", -1.0, 0.0, 0
    for url in urls:
        times, url_queries = _time_url(client, url, runs)
        median = statistics.median(times)
        if median > worst_median:
            worst_url, worst_median = url, median
        slowest = max(slowest, max(times))
        queries = max(queries, url_queries)
    return PageResult(page, len(urls), worst_median, slowest, queries, worst_url)


def measure_pages(user: User, runs: int = 5) -> list[PageResult]:
    """Measure the list pages, the page of every host and the pages of every lab, signed in as
    ``user``."""
    client = Client(HTTP_HOST=_host_header())
    client.force_login(user)
    try:
        results = [_page_result(page, client, [reverse(name)], runs) for page, name in LIST_PAGES]
        for model, pages in ((Host, HOST_PAGES), (Lab, LAB_PAGES)):
            ids = list(model.objects.order_by("pk").values_list("pk", flat=True))
            for page, name, query in pages:
                urls = [reverse(name, args=[pk]) + query for pk in ids]
                if urls:
                    results.append(_page_result(page, client, urls, runs))
    finally:
        client.logout()
    return results
