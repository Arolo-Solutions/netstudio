"""The operation and job of a web terminal.

A terminal is a ``terminal`` operation of the lab (the audit in the Activity tab, which holds
nothing: ``HOLDS_LAB``) with one ``terminal.session`` job, run by the daemon while the terminal
is open. ``apps.terminals`` owns the session and calls these services.
"""

from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.operations.models import Job, Operation
from apps.operations.services.deploy_files import SEALED_PASSWORD
from apps.operations.services.operations import create_operation


def queue_terminal(lab, user, payload: dict[str, Any], options: dict[str, Any]) -> Operation:
    """Create the ``terminal`` operation of ``lab`` with its ``terminal.session`` job."""
    return create_operation(
        Operation.Kind.TERMINAL,
        host=lab.host,
        lab=lab,
        user=user,
        jobs=[(Job.Type.TERMINAL_SESSION, payload)],
        options=options,
    )


def forget_password(operation: Operation) -> None:
    """Remove the sealed password from the job of ``operation``: the session is over."""
    for job in Job.objects.filter(operation=operation, type=Job.Type.TERMINAL_SESSION):
        if SEALED_PASSWORD in job.payload:
            payload = {key: value for key, value in job.payload.items() if key != SEALED_PASSWORD}
            Job.objects.filter(pk=job.pk).update(payload=payload)


def end_terminal(operation: Operation, summary: str, *, failed: bool = False) -> None:
    """End the terminal ``operation`` from NetStudio's side (no daemon result to wait for).

    Its job, if not over, is ``expired``: a daemon still holding it gets 409 at its next call
    and stops the session. The summary is the end of the session in plain words.
    """
    now = timezone.now()
    with transaction.atomic():
        operation = Operation.objects.select_for_update().get(pk=operation.pk)
        if not operation.is_active:
            return
        Job.objects.filter(operation=operation).exclude(
            status__in=(Job.Status.SUCCEEDED, Job.Status.FAILED, Job.Status.EXPIRED)
        ).update(status=Job.Status.EXPIRED, error=summary[:500], finished_at=now, updated_at=now)
        operation.finish(Operation.Status.FAILED if failed else Operation.Status.SUCCEEDED, summary)
    forget_password(operation)
