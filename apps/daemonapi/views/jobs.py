"""The job queue of a host: long-poll, claim, log and result."""

import time
from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse

from apps.daemonapi.payloads import read_log_lines, read_result, read_wait
from apps.daemonapi.views.base import DaemonView
from apps.operations.models import Job
from apps.operations.services import append_job_log, claim_job, finish_job, next_job
from apps.operations.services.deploy_files import daemon_payload

#: Longest wait of the long-poll, and the default.
MAX_WAIT = 25
#: Seconds between two looks at the queue while the long-poll waits.
POLL_INTERVAL = 1.0


def job_json(job: Job) -> dict[str, Any]:
    """Return what the daemon needs to run ``job``."""
    return {
        "id": job.pk,
        "type": job.type,
        "payload": daemon_payload(job.payload),
        "operation_id": job.operation_id,
        "sequence": job.sequence,
        "attempt": job.attempt,
        "status": job.status,
    }


class NextJobView(DaemonView):
    """``GET /jobs/next?wait=25``: the next job, or 204 when none came within ``wait`` s."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Look at the queue every ``POLL_INTERVAL`` until a job is ready or the wait ends."""
        wait = read_wait(request.GET.get("wait"), MAX_WAIT, MAX_WAIT)
        deadline = time.monotonic() + wait
        while True:
            job = next_job(self.host)
            if job is not None:
                return JsonResponse(job_json(job))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return HttpResponse(status=204)
            time.sleep(min(POLL_INTERVAL, remaining))


class ClaimJobView(DaemonView):
    """``POST /jobs/<id>/claim``: take the job; idempotent for the same daemon."""

    def post(self, request: HttpRequest, job_id: int) -> HttpResponse:
        """Claim the job and return it."""
        return JsonResponse(job_json(claim_job(self.host, job_id)))


class JobLogView(DaemonView):
    """``POST /jobs/<id>/log``: append log lines to the operation log (batched by the daemon)."""

    def post(self, request: HttpRequest, job_id: int) -> HttpResponse:
        """Append the lines."""
        lines, seq = read_log_lines(self.read_json())
        append_job_log(self.host, job_id, lines, seq)
        return HttpResponse(status=204)


class JobResultView(DaemonView):
    """``POST /jobs/<id>/result``: the final status and result of the job.

    A ``config.save`` result carries every node's configuration (up to 10 MB each):
    its body is capped by ``DAEMON_RESULT_MAX_BYTES``, not by ``DATA_UPLOAD_MAX_MEMORY_SIZE``.
    """

    body_limit_setting = "DAEMON_RESULT_MAX_BYTES"

    def post(self, request: HttpRequest, job_id: int) -> HttpResponse:
        """Record the result; answer the job as NetStudio now sees it."""
        status, result, error = read_result(self.read_json())
        return JsonResponse(job_json(finish_job(self.host, job_id, status, result, error)))
