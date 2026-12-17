"""Celery tasks of the operations app: the work NetStudio itself does in an operation."""

import logging

from celery import shared_task

from apps.operations.models import Operation
from apps.operations.services import provision
from apps.operations.services.labs import continue_start
from apps.operations.services.lost import TASK_ERROR, fail_waiting_operation, sweep_lost_operations
from apps.operations.services.redeploy import continue_redeploy

logger = logging.getLogger(__name__)


@shared_task(name="apps.operations.tasks.check_image_updates")
def check_image_updates(operation_id: int) -> str:
    """Image updates of a lab start, then the jobs of the start.

    Also for Apply now, whose start part pulls the updates the lab setting asks for:
    then the destroy and start jobs. No retry: a registry that cannot be reached or a pull that
    fails is logged in the operation, and the start goes on with the copies in the library.
    An unexpected error fails the operation, so that it does not hold the lab.
    """
    kind = Operation.objects.filter(pk=operation_id).values_list("kind", flat=True).first()
    try:
        if kind == Operation.Kind.LAB_REDEPLOY:
            operation = continue_redeploy(operation_id)
        else:
            operation = continue_start(operation_id)
    except Exception:
        logger.exception("check_image_updates(%s) failed", operation_id)
        fail_waiting_operation(operation_id, TASK_ERROR)
        return Operation.Status.FAILED
    status = operation.status if operation is not None else "skipped"
    logger.info("check_image_updates(%s): %s", operation_id, status)
    return status


@shared_task(name="apps.operations.tasks.sweep_lost_operations")
def sweep_lost_operations_task() -> int:
    """Every 5 minutes: fail the starts and Apply now whose image check task was lost."""
    failed = sweep_lost_operations()
    logger.info("sweep_lost_operations: %d operation(s) failed", len(failed))
    return len(failed)


@shared_task(name="apps.operations.tasks.provision_first_run")
def provision_first_run(instance_id: int) -> str:
    """The automatic provisioning of a stack instance whose packs are read from Git first: out
    of the transaction of the job result that ended the step before it."""
    operation = provision.provision_first_run(instance_id)
    status = operation.status if operation is not None else "skipped"
    logger.info("provision_first_run(%s): %s", instance_id, status)
    return status


@shared_task(name="apps.operations.tasks.sweep_daemon_upgrades")
def sweep_daemon_upgrades() -> dict[str, int]:
    """Daemon updates: queue the asked ones once the host is idle, fail the late ones,
    ask the automatic ones."""
    from apps.operations.services.daemon_upgrade import sweep

    counts = sweep()
    if any(counts.values()):
        logger.info("sweep_daemon_upgrades: %s", counts)
    return counts
