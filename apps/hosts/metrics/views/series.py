"""Chart data: JSON charts read by ``static/js/usage-charts.js``.

JSON rather than HTML: ApexCharts draws from data in the browser. ``?range=`` is ``1h``,
``24h`` or ``7d`` (``apps.hosts.metrics.services.series.RANGES``), or ``custom`` with ``?from=&to=``
(ISO 8601) for a custom range; a custom range it cannot show,
an empty start or end included, answers 400 with ``{"error": ...}``, which the page shows.

The answer is ``{range, step, from, to, charts}``: ``charts`` holds each chart of the page
ready to draw (``apps.hosts.metrics.services.charts``: lines with their role, maximum, format, the
text of an empty chart), so the page decides nothing.
"""

from collections.abc import Callable

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views import View

from apps.core.mixins import LabAccessMixin, RoleRequiredMixin
from apps.hosts.metrics.services import RangeError, host_lab_series, host_series, lab_series
from apps.hosts.metrics.services.charts import host_charts, lab_charts
from apps.hosts.models import Host

#: The keys of the period that every answer keeps from the series.
WINDOW_KEYS = ("range", "step", "from", "to")


def _answer(build: Callable[[], dict], charts: Callable[[dict], dict]) -> HttpResponse:
    """Return the period and the ``charts`` of the series ``build`` gives, as JSON, or 400 with
    the reason of a bad range."""
    try:
        data = build()
    except RangeError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    answer = {key: data[key] for key in WINDOW_KEYS}
    answer["charts"] = charts(data)
    return JsonResponse(answer)


class HostSeriesView(RoleRequiredMixin, View):
    """CPU, memory and disk of a host, and of each of its labs, over the range (administrators)."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Return the series as JSON."""
        host = get_object_or_404(Host, pk=pk)
        return _answer(lambda: host_series(host, request.GET), host_charts)


class HostLabSeriesView(RoleRequiredMixin, View):
    """CPU and memory of the nodes of one lab of a host (host Overview, ``?lab=``)."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Return the series as JSON."""
        host = get_object_or_404(Host, pk=pk)
        return _answer(
            lambda: host_lab_series(host, request.GET.get("lab", ""), request.GET), lab_charts
        )


class LabSeriesView(LabAccessMixin, View):
    """CPU and memory of the nodes of a lab over the range (lab page, read access)."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the series as JSON."""
        return _answer(lambda: lab_series(self.lab, request.GET), lab_charts)
