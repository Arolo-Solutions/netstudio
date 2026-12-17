"""Node readiness, every 30 s while a node is not ready (``POST /readiness``)."""

import logging

from django.db import transaction
from django.http import HttpRequest, HttpResponse

from apps.daemonapi.payloads import read_readiness
from apps.daemonapi.views.base import DaemonView
from apps.labs.services.readiness import Reported, apply_host_readiness

logger = logging.getLogger(__name__)


class ReadinessView(DaemonView):
    """``POST /readiness``: the Docker health and SSH probe of the lab containers of the host."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Store the readiness of the nodes of the NetStudio labs of the host."""
        containers = read_readiness(self.read_json())
        items = [
            (c.lab, c.lab_id, Reported(c.node, c.state, c.health, c.ssh_ready, c.service_ports))
            for c in containers
        ]
        with transaction.atomic():
            labs = apply_host_readiness(self.host, items)
        logger.debug("Readiness of host %s: %d containers, %d labs", self.host.pk, len(items), labs)
        return HttpResponse(status=202)
