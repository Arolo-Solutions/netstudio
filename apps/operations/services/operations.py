"""Creating operations and their jobs: the only place where a ``Job`` is created."""

import logging
from collections.abc import Iterable
from typing import Any

from django.db import transaction

from apps.core import events
from apps.hosts.models import Host
from apps.operations.models import Job, Operation

logger = logging.getLogger(__name__)


def _target(lab, image, host: Host | None, options: dict) -> str:
    """Return what an operation is about, for its event."""
    nodes = [options["node"]] if options.get("node") else options.get("nodes") or ()
    names = ", ".join(node for node in nodes if isinstance(node, str))
    parts = [
        f"lab {lab.name}" if lab else "",
        f"node{'s' if len(nodes) > 1 else ''} {names}" if names else "",
        f"image {image.reference}" if image else "",
        f"host {host.name}" if host and not lab else "",
    ]
    text = ", ".join(part for part in parts if part)
    return text[:1].upper() + text[1:]


def create_operation(
    kind: str,
    *,
    host: Host | None = None,
    lab=None,
    image=None,
    user=None,
    jobs: Iterable[tuple[str, dict[str, Any]]] = (),
    options: dict[str, Any] | None = None,
) -> Operation:
    """Create an operation of ``kind`` and its ``jobs`` (type, payload), in ``sequence`` order.

    Every job goes to ``host``: an operation that needs work on a host is about that host.
    ``lab`` and ``image`` are the lab and the image the operation is about, if any.
    """
    jobs = list(jobs)
    if jobs and host is None:
        raise ValueError("An operation with jobs needs a host")
    with transaction.atomic():
        operation = Operation.objects.create(
            kind=kind, host=host, lab=lab, image=image, user=user, options=options or {}
        )
        Job.objects.bulk_create(
            Job(operation=operation, host=host, type=job_type, payload=payload, sequence=index)
            for index, (job_type, payload) in enumerate(jobs)
        )
        if events.enabled():
            target = _target(lab, image, host, operation.options)
            events.record(f"operation.{kind}", target, user=user)
    logger.info(
        "Operation %s (%s) created with %d job(s) for host %s",
        operation.pk,
        kind,
        len(jobs),
        host.pk if host else None,
    )
    return operation


def add_jobs(operation: Operation, jobs: Iterable[tuple[str, dict[str, Any]]]) -> None:
    """Add ``jobs`` (type, payload) to ``operation``, after the ones it has, on its host.

    For an operation whose jobs depend on a step NetStudio runs first (the image updates of a
    lab start): it is created without jobs, and gets them once the step is over.
    """
    jobs = list(jobs)
    if not jobs:
        return
    if operation.host_id is None:
        raise ValueError("An operation with jobs needs a host")
    with transaction.atomic():
        last = operation.jobs.order_by("-sequence").values_list("sequence", flat=True).first()
        start = 0 if last is None else last + 1
        Job.objects.bulk_create(
            Job(
                operation=operation,
                host_id=operation.host_id,
                type=job_type,
                payload=payload,
                sequence=start + index,
            )
            for index, (job_type, payload) in enumerate(jobs)
        )
    logger.info("Operation %s: %d job(s) added", operation.pk, len(jobs))


def request_host_facts(host: Host, user=None) -> Operation:
    """Ask the daemon of ``host`` for a fresh report ("Refresh"): a ``host.facts`` job.

    A check of the host that is still queued or running is reused rather than doubled. The job
    waits in the host queue while the host is offline.
    """
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host.pk).first()
        current = Operation.objects.filter(
            host=host, kind=Operation.Kind.HOST_CHECK, status__in=Operation.ACTIVE_STATUSES
        ).first()
        if current is not None:
            return current
        return create_operation(
            Operation.Kind.HOST_CHECK,
            host=host,
            user=user,
            jobs=[(Job.Type.HOST_FACTS, {})],
        )
