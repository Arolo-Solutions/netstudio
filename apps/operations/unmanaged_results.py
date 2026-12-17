"""What NetStudio does with "Manage and restart" of a lab started by hand.

The operation ``unmanaged_destroy`` (about the new draft lab) holds one ``lab.destroy_unmanaged``
job: the daemon destroys the lab started by hand by its topology file, keeping its volumes.

- Result handler: once the daemon reports the destroy, the labs started by hand of the group
  are forgotten (their containers are gone: the next inventory would drop them too), so that
  the new lab can take their name.
- Operation handler: when the operation succeeded, the new lab starts (the usual start, same
  checks as the Start button); when it failed, the lab stays a draft, nothing is started, and
  the log says so. A start that is refused is told in the same log.

Registered by ``OperationsConfig.ready()``.
"""

import logging

from django.core.exceptions import PermissionDenied

from apps.hosts.models import UnmanagedLab
from apps.operations.handlers import operation_handler, result_handler
from apps.operations.models import Job, Operation
from apps.operations.services.labs import LabActionRefused, start_lab

logger = logging.getLogger(__name__)


@result_handler(Job.Type.LAB_DESTROY_UNMANAGED)
def apply_unmanaged_destroy(job: Job) -> None:
    """Forget the labs started by hand the job destroyed; log what stayed on the host."""
    if job.status != Job.Status.SUCCEEDED:
        return
    names = [job.payload.get("lab"), *(job.payload.get("also") or [])]
    UnmanagedLab.objects.filter(host_id=job.host_id, name__in=[n for n in names if n]).delete()
    leftovers = [item for item in job.result.get("leftovers") or [] if isinstance(item, str)]
    if leftovers:
        job.operation.append_log([f"Warning: left on the host: {', '.join(leftovers)}."])
    job.operation.append_log(
        [f"Lab {job.payload.get('lab')} started by hand stopped, its volumes are kept."]
    )


@operation_handler(Operation.Kind.UNMANAGED_DESTROY)
def end_unmanaged_destroy(operation: Operation) -> None:
    """Start the new lab once the lab started by hand is destroyed; keep it a draft otherwise."""
    lab = operation.lab
    if lab is None:
        return
    if operation.status != Operation.Status.SUCCEEDED:
        operation.append_log(
            [
                f"The lab started by hand was not stopped: {lab.name} stays a draft and is"
                " not started. Fix the cause, then stop the lab by hand or try again."
            ]
        )
        return
    try:
        start = start_lab(lab, operation.user)
    except (LabActionRefused, PermissionDenied) as exc:
        operation.append_log(
            [f"The lab started by hand is stopped, but {lab.name} did not start: {exc}"]
        )
        return
    operation.append_log([f"Starting {lab.name} (operation {start.pk})."])
