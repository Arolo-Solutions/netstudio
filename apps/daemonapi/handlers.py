"""What NetStudio does with the daemon reports: result handlers of the job types whose result
is about the host, and the inventory consumer of the images."""

import logging
from collections import Counter
from typing import Any

from apps.catalog.models import Image
from apps.daemonapi.payloads import (
    ENSURE_STATUSES,
    REMOVE_STATUSES,
    ImageOutcome,
    read_image_outcomes,
    read_inventory_images,
    read_report,
)
from apps.daemonapi.services.host_images import apply_inventory_images, set_present
from apps.daemonapi.services.inventory import inventory_consumer
from apps.daemonapi.services.reports import apply_report
from apps.hosts.models import Host
from apps.operations.handlers import result_handler
from apps.operations.models import Job

logger = logging.getLogger(__name__)

#: How the image outcomes of an image job are counted in its ``images:`` log line.
_COUNT_TEXT = {
    "present": "already on {host}",
    "loaded": "loaded",
    "removed": "removed",
    "absent": "not on {host}",
    "in_use": "in use",
    "error": "failed",
}
#: Outcomes the daemon does not log as it goes: one line each, with the error.
_EXPLAINED = {"in_use": "not removed, a container uses it", "error": "failed"}


@result_handler(Job.Type.HOST_FACTS)
def apply_host_facts(job: Job) -> None:
    """Store the facts of a succeeded ``host.facts`` job on its host ("Refresh").

    The result has the shape of a heartbeat: versions and ``facts``. A result that does not
    match raises ``BadPayload``, which fails the job.
    """
    if job.status != Job.Status.SUCCEEDED:
        return
    apply_report(job.host, read_report(job.result), requested=True)
    logger.info("Facts of host %s refreshed by job %s", job.host_id, job.pk)


@inventory_consumer
def apply_inventory(host: Host, inventory: dict[str, list[Any]]) -> None:
    """Update which library images are on ``host`` from its inventory."""
    apply_inventory_images(host, read_inventory_images(inventory["images"]))


def _outcomes(job: Job, statuses: tuple[str, ...]) -> list[ImageOutcome]:
    """Read the image outcomes of ``job``, keep those of images of its payload, log them.

    The daemon already logged each image as it went (``... is already on the host``,
    ``...: loaded``): the result adds one ``images:`` count line, plus
    one line per image that failed or stayed in use, with its error, unless the job error
    (logged by ``finish_job``) already names that image.
    """
    asked = {item.get("id") for item in job.payload.get("images", []) if isinstance(item, dict)}
    outcomes = [item for item in read_image_outcomes(job.result, statuses) if item.id in asked]
    if not outcomes:
        return outcomes
    names = dict(Image.objects.filter(pk__in=asked).values_list("pk", "reference"))
    counts = Counter(item.status for item in outcomes)
    parts = [
        f"{counts[status]} {text.format(host=job.host.name)}"
        for status, text in _COUNT_TEXT.items()
        if counts[status]
    ]
    if job.type == Job.Type.IMAGES_ENSURE:
        parts.insert(0, f"{len(outcomes)} needed")
    lines = [f"images: {', '.join(parts)}"]
    for item in outcomes:
        name = names.get(item.id, f"image {item.id}")
        # The daemon fails the job with an error naming each such image ("<reference>: ..."),
        # which the log already shows as "Job ... failed: ...": not twice.
        if item.status in _EXPLAINED and f"{name}: " not in job.error:
            line = f"{name}: {_EXPLAINED[item.status]}"
            lines.append(f"{line}: {item.error}" if item.error else line)
    job.operation.append_log(lines)
    return outcomes


@result_handler(Job.Type.IMAGES_ENSURE)
def apply_images_ensure(job: Job) -> None:
    """Mark the images the daemon loaded, or found already there, as present."""
    outcomes = _outcomes(job, ENSURE_STATUSES)
    set_present(job.host, [o.id for o in outcomes if o.status in ("loaded", "present")], True)


@result_handler(Job.Type.IMAGES_REMOVE)
def apply_images_remove(job: Job) -> None:
    """Mark the images the daemon removed, or did not find, as absent."""
    outcomes = _outcomes(job, REMOVE_STATUSES)
    set_present(job.host, [o.id for o in outcomes if o.status in ("removed", "absent")], False)
