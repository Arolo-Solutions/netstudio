"""Pulls and uploads in the Activity: one ``Operation`` each.

A pull or an upload runs on the NetStudio side (Celery), so its operation has no job: it is
opened when the work is queued, moved to ``running`` when the task starts, and finished by the
task with its log and a one-line summary. The operations app owns the model; this module only
uses its service (``create_operation``) and the model's own methods.
"""

import logging

from apps.operations.models import Operation

logger = logging.getLogger(__name__)

PULL = Operation.Kind.IMAGE_PULL
PUSH = Operation.Kind.IMAGE_PUSH
UPLOAD = Operation.Kind.IMAGE_UPLOAD

#: Key of ``options``: True when the pull gave the image already in the library.
SAME_IMAGE_OPTION = "already_in_library"


def open_operation(kind: str, *, image=None, user=None, options: dict | None = None) -> Operation:
    """Create the operation of a pull or an upload (``queued``)."""
    # Here: apps.operations.services imports the images services (start updates).
    from apps.operations.services.operations import create_operation

    return create_operation(kind, image=image, user=user, options=options or {})


def pull_operation(image_pk: int) -> Operation | None:
    """Return the pull operation of the ``pulling`` image ``image_pk`` still open, if any."""
    return (
        Operation.objects.filter(kind=PULL, image_id=image_pk, status__in=Operation.ACTIVE_STATUSES)
        .order_by("-created_at")
        .first()
    )


def upload_operation(upload_pk: int) -> Operation | None:
    """Return the operation of upload ``upload_pk`` still open, if any."""
    return (
        Operation.objects.filter(
            kind=UPLOAD, options__upload=upload_pk, status__in=Operation.ACTIVE_STATUSES
        )
        .order_by("-created_at")
        .first()
    )


def start(operation: Operation | None, *lines: str, now=None) -> None:
    """Mark ``operation`` running and log ``lines``."""
    if operation is None:
        return
    operation.mark_running(now=now)
    operation.append_log(list(lines))


def log(operation: Operation | None, *lines: str) -> None:
    """Append ``lines`` to the log of ``operation``."""
    if operation is not None:
        operation.append_log(list(lines))


def succeed(
    operation: Operation | None, summary: str, image=None, *, same_image: bool = False
) -> None:
    """End ``operation`` as succeeded; ``image`` replaces the image it is about.

    A pull that gives the image already in the library (``same_image``) drops its own row: the
    operation then points at the live copy, so the Activity still names it, and records the
    outcome in its options for ``finished_pulls``.
    """
    if operation is None:
        return
    if image is not None and operation.image_id != image.pk:
        operation.image = image
        operation.image_reference = image.reference
        operation.save(update_fields=["image", "image_reference", "updated_at"])
    if same_image:
        operation.options = {**(operation.options or {}), SAME_IMAGE_OPTION: True}
        operation.save(update_fields=["options", "updated_at"])
    operation.append_log([summary])
    operation.finish(Operation.Status.SUCCEEDED, summary)


def fail(operation: Operation | None, summary: str) -> None:
    """End ``operation`` as failed with ``summary`` (the reason shown in the Activity)."""
    if operation is None:
        return
    operation.append_log([f"failed: {summary}"])
    operation.finish(Operation.Status.FAILED, summary)
    logger.info("Operation %s (%s) failed: %s", operation.pk, operation.kind, summary)


def finished_pulls(since) -> list[tuple[str, str]]:
    """Return ``(status, message)`` for each pull finished at or after ``since``.

    The library polls while a pull runs and shows these as toasts, so the administrator sees
    how a pull ended, in particular one that gave the image already in the library: its own
    row is dropped, and the operation points at the copy that was there before it.
    """
    rows = (
        Operation.objects.filter(
            kind=PULL,
            finished_at__gte=since,
            status__in=(Operation.Status.SUCCEEDED, Operation.Status.FAILED),
        )
        .select_related("image")
        .order_by("finished_at")
    )
    results = []
    for operation in rows:
        image = operation.image
        reference = operation.image_reference or (image.reference if image else "")
        if operation.status != Operation.Status.SUCCEEDED:
            results.append(("error", operation.summary or f"Pull of {reference} failed."))
        elif image is not None and (operation.options or {}).get(SAME_IMAGE_OPTION):
            results.append(
                (
                    "success",
                    f"{reference} is already in the library (same tag and image id "
                    f"{image.short_id}): nothing was added.",
                )
            )
        else:
            results.append(("success", f"{reference} pulled into the library."))
    return results


def pushes_running() -> bool:
    """True while a push to an online host is queued or running: the library then
    follows it until "Present on" changes. A push waiting for an offline host is not followed."""
    return Operation.objects.filter(
        kind=PUSH, status__in=Operation.ACTIVE_STATUSES, host__status="online"
    ).exists()


def finished_pushes(since) -> list[tuple[str, str]]:
    """Return ``(status, message)`` for each push finished at or after ``since``."""
    rows = (
        Operation.objects.filter(
            kind=PUSH,
            finished_at__gte=since,
            status__in=(Operation.Status.SUCCEEDED, Operation.Status.FAILED),
        )
        .select_related("host", "image")
        .order_by("finished_at")
    )
    results = []
    for operation in rows:
        reference = operation.image_reference or (
            operation.image.reference if operation.image else "the image"
        )
        host = operation.host.name if operation.host else "the host"
        if operation.status == Operation.Status.SUCCEEDED:
            results.append(("success", f"{reference} is present on {host}."))
        else:
            reason = operation.summary or "the transfer failed"
            results.append(("error", f"Push of {reference} to {host}: {reason}"))
    return results
