"""Lab operations that wait for a Celery task which was lost.

A start with registry images, and an Apply now with "Update images at start" on, have no job
while the task ``check_image_updates`` checks and pulls the images: the job expiry
(``expire_stale_jobs``) never sees them. When that task is lost (worker restarted, broker down
when it was queued) the operation would hold the lab for ever: a start leaves it ``deploying``,
an Apply now answers "Apply now is in progress" to every later action.

``sweep_lost_operations`` (Celery beat) fails such an operation once it has written nothing to
its log for ``LOST_AFTER``, and ``fail_waiting_operation`` is also what the task calls when its
service raises. The lab ends as a failed start or a failed Apply now leaves it: ``failed`` for
a start (it can start again), as it was for an Apply now (nothing was destroyed yet).
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.catalog.images.services.pull import STALE_AFTER as PULL_STALE_AFTER
from apps.operations.models import Job, Operation
from apps.operations.services.jobs import _apply_operation_handler
from apps.operations.services.labs import _lock

logger = logging.getLogger(__name__)

#: The longest silence of a healthy task is one image pull: every other step writes a log line
#: within seconds (a registry check times out after 10 s), and a pull is cut by its skopeo
#: timeouts (``PULL_STALE_AFTER``, about 67 min). Past that and a margin, the task is lost.
LOST_AFTER = PULL_STALE_AFTER + timedelta(minutes=15)

LOST_START = (
    "The image check of the start did not finish (the NetStudio worker stopped or lost its"
    " task): start the lab again."
)
LOST_REDEPLOY = (
    "The image updates of Apply now did not finish (the NetStudio worker stopped or lost its"
    " task). Nothing was stopped: apply the changes again."
)
TASK_ERROR = "Unexpected error during the image check, see the server log."
#: Operation kinds whose image step runs in ``check_image_updates``.
KINDS = (Operation.Kind.LAB_START, Operation.Kind.LAB_REDEPLOY)


def waits_for_task(operation: Operation) -> bool:
    """True when ``operation`` waits for ``check_image_updates`` to create its jobs.

    A start without any job; an Apply now that is not waiting for the user, still expects its
    destroy and start jobs and has no job queued or held (its extraction is over).
    """
    if not operation.is_active or operation.status == Operation.Status.WAITING_USER:
        return False
    if operation.kind == Operation.Kind.LAB_START:
        return not operation.jobs.exists()
    if operation.kind == Operation.Kind.LAB_REDEPLOY:
        pending = operation.jobs.filter(status__in=[Job.Status.QUEUED, *Job.HELD_STATUSES])
        return operation.awaits_more_jobs and not pending.exists()
    return False


def fail_waiting_operation(operation_id: int, message: str = "", idle_before=None) -> bool:
    """Fail the operation if it still waits for its task; return True when it was failed.

    The lab moves as for any failed start or Apply now (the end handler of the operation).
    ``message`` defaults to the lost-task reason of the kind. With ``idle_before``, an
    operation that logged something since (its task woke up) is left alone.
    """
    with transaction.atomic():
        operation = (
            Operation.objects.select_for_update().filter(pk=operation_id, kind__in=KINDS).first()
        )
        if operation is None or operation.lab is None:
            return False
        _lock(operation.lab)
        if not waits_for_task(operation):
            return False
        if idle_before is not None and operation.updated_at >= idle_before:
            return False
        if not message:
            message = LOST_START if operation.kind == Operation.Kind.LAB_START else LOST_REDEPLOY
        operation.append_log([f"failed: {message}"])
        operation.finish(Operation.Status.FAILED, message)
        _apply_operation_handler(operation)
    logger.warning("Operation %s (%s) failed: %s", operation_id, operation.kind, message)
    return True


def sweep_lost_operations(now=None) -> list[int]:
    """Fail the starts and Apply now silent for ``LOST_AFTER`` with no job; return their ids."""
    idle_before = (now or timezone.now()) - LOST_AFTER
    candidates = Operation.objects.filter(
        kind__in=KINDS,
        status__in=[Operation.Status.QUEUED, Operation.Status.RUNNING],
        updated_at__lt=idle_before,
    ).values_list("pk", flat=True)
    return [pk for pk in candidates if fail_waiting_operation(pk, idle_before=idle_before)]
