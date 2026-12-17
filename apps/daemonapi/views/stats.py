"""Resource use of the lab containers, every minute (``POST /stats``)."""

from django.http import HttpRequest, HttpResponse

from apps.daemonapi.views.base import DaemonView
from apps.hosts.metrics.payloads import read_stats
from apps.hosts.metrics.services import record_node_samples


class StatsView(DaemonView):
    """``POST /stats``: CPU and memory of each running containerlab container of the host."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Store one node sample per container."""
        record_node_samples(self.host, read_stats(self.read_json()))
        return HttpResponse(status=202)
