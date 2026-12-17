"""Git operations of the labs: commit, push and pull run here, not in a ``Job``."""

import logging

from celery import shared_task

from apps.gitsync.services.operations import run_operation, sweep_lost_git_operations
from apps.operations.models import Operation

logger = logging.getLogger(__name__)


@shared_task(name="apps.gitsync.tasks.run_git_operation")
def run_git_operation(operation_id: int) -> str:
    """Run the queued Git operation ``operation_id``; return its final status."""
    operation = Operation.objects.select_related("lab", "user").filter(pk=operation_id).first()
    if operation is None:
        logger.warning("run_git_operation: operation %s not found", operation_id)
        return ""
    logger.info("run_git_operation %s (%s) started", operation_id, operation.kind)
    run_operation(operation)
    logger.info("run_git_operation %s: %s", operation_id, operation.status)
    return operation.status


@shared_task(name="apps.gitsync.tasks.sweep_git_operations")
def sweep_git_operations() -> int:
    """Every 5 minutes: fail the Git operations whose task was lost."""
    failed = sweep_lost_git_operations()
    logger.info("sweep_git_operations: %d operation(s) failed", len(failed))
    return len(failed)
