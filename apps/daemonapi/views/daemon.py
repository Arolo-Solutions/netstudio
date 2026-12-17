"""Enrollment, heartbeat and inventory of the daemon."""

from django.http import HttpRequest, HttpResponse, JsonResponse

from apps.daemonapi.payloads import (
    read_enroll,
    read_inventory,
    read_job_types,
    read_report,
    read_running_jobs,
)
from apps.daemonapi.services import (
    EnrollmentRefused,
    apply_report,
    enroll,
    receive_inventory,
)
from apps.daemonapi.views.base import DaemonView, error
from apps.hosts.metrics.services import record_host_sample
from apps.operations.services import report_running_jobs, stale_job_ids
from apps.operations.services.daemon_upgrade import note_report

#: Seconds between two heartbeats, told to the daemon at enrollment.
HEARTBEAT_INTERVAL = 15


class EnrollView(DaemonView):
    """``POST /enroll``: exchange an enrollment token for the daemon credential.

    Public on purpose: the one-time enrollment token in the body is the authentication.
    """

    public = True

    def post(self, request: HttpRequest) -> HttpResponse:
        """Check the token, issue the credential, store the first report."""
        token, report = read_enroll(self.read_json())
        try:
            host, secret = enroll(token, report)
        except EnrollmentRefused:
            return error(
                401,
                "token_invalid",
                "The enrollment token is unknown, already used, revoked or expired. "
                "Generate a new one on the host page.",
            )
        return JsonResponse(
            {
                "daemon_id": host.pk,
                # Its name before the rename (2026-11-03), for a daemon not upgraded yet.
                "agent_id": host.pk,
                "secret": secret,
                "host": {"id": host.pk, "name": host.name},
                "heartbeat_interval": HEARTBEAT_INTERVAL,
            },
            status=201,
        )


class HeartbeatView(DaemonView):
    """``POST /heartbeat``: versions, facts and running jobs, every 15 s.

    The CPU, memory and disk of the facts are also kept, once a minute.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        """Store the report and the progress of the running jobs; answer the host status."""
        data = self.read_json()
        report = read_report(data)
        running = read_running_jobs(data)
        job_types = read_job_types(data)
        apply_report(self.host, report)
        if self.host.daemon_job_types != job_types:
            self.host.daemon_job_types = job_types
            self.host.save(update_fields=["daemon_job_types", "updated_at"])
        note_report(self.host)
        record_host_sample(self.host)
        report_running_jobs(self.host, running)
        # Jobs NetStudio ended while the daemon still runs them (a start cancelled by a stop).
        answer: dict[str, object] = {"host_status": self.host.status}
        if stale := stale_job_ids(self.host, running):
            answer["cancel_jobs"] = stale
        return JsonResponse(answer)


class InventoryView(DaemonView):
    """``POST /inventory``: what runs on the host, every 5 min and on demand."""

    def post(self, request: HttpRequest) -> HttpResponse:
        """Hand the inventory to its consumers."""
        receive_inventory(self.host, read_inventory(self.read_json()))
        return HttpResponse(status=202)
