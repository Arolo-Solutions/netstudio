"""Sending images to hosts and removing them: ``images.ensure``, ``images.remove``.

The daemon downloads each archive from ``GET /daemon/v1/images/<id>/archive`` and loads it into
Docker. Job payloads:

- ``images.ensure``: ``{"images": [{id, reference, image_id, layers, size_bytes, url}]}``; the
  daemon skips an image whose reference is already there with the same layers, checks free
  space, downloads (resuming with ``Range``) and loads the others.
- ``images.remove``: ``{"images": [{id, reference, image_id, layers}]}``; the daemon removes
  the reference when it carries those layers.
"""

import logging
from typing import Any

from django.conf import settings
from django.db import transaction
from django.template.defaultfilters import filesizeformat
from django.urls import reverse

from apps.catalog.images.services.archive import archive_file, diff_ids
from apps.catalog.models import Image
from apps.hosts.models import Host
from apps.labs.models import Lab
from apps.operations.models import Job, Operation
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)


class ImageTransferRefused(Exception):
    """The image cannot be sent to or removed from the host; the message says why."""


def archive_url(image: Image) -> str:
    """Return the absolute URL the daemon downloads the archive of ``image`` from."""
    path = reverse("daemonapi:image-archive", args=[image.pk])
    return f"{settings.NETSTUDIO_PUBLIC_URL.rstrip('/')}{path}"


def image_entry(image: Image, *, download: bool = True) -> dict[str, Any]:
    """Return what the daemon needs to know about ``image`` in an image job payload."""
    entry: dict[str, Any] = {
        "id": image.pk,
        "reference": image.reference,
        "image_id": image.image_id,
        "layers": diff_ids(image),
    }
    if download:
        entry["size_bytes"] = image.size_bytes
        entry["url"] = archive_url(image)
    return entry


def _check_host(host: Host) -> None:
    """Refuse a host whose daemon was never installed or is revoked."""
    if host.active_credential is None:
        raise ImageTransferRefused(f"{host.name} has no daemon: install it first.")


def _active(kind: str, host: Host, image: Image) -> Operation | None:
    """Return the operation of ``kind`` for ``image`` on ``host`` still queued or running."""
    return Operation.objects.filter(
        kind=kind, host=host, image=image, status__in=Operation.ACTIVE_STATUSES
    ).first()


def check_send(image: Image, host: Host) -> None:
    """Raise ``ImageTransferRefused`` when ``image`` cannot be sent to ``host``.

    Refused: no archive in the library, no daemon on the host, or less free disk in the last
    report of the host than the image size (the daemon checks again before the
    download).
    """
    if archive_file(image) is None:
        raise ImageTransferRefused(f"{image.reference} has no archive in the library.")
    _check_host(host)
    free = host.host_facts.disk_free_bytes
    if free is not None and image.size_bytes > free:
        raise ImageTransferRefused(
            f"{image.reference} does not fit on {host.name}: "
            f"{filesizeformat(image.size_bytes)} for {filesizeformat(free)} free."
        )


def send_image(image: Image, host: Host, user=None) -> Operation:
    """Queue the transfer of ``image`` to ``host`` ("Push"): an ``images.ensure`` job.

    A transfer of the same image to the same host still queued or running is reused. The job
    waits in the host queue while the host is offline. Raise
    ``ImageTransferRefused`` as ``check_send`` does.
    """
    check_send(image, host)
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host.pk).first()
        current = _active(Operation.Kind.IMAGE_PUSH, host, image)
        if current is not None:
            return current
        operation = create_operation(
            Operation.Kind.IMAGE_PUSH,
            host=host,
            image=image,
            user=user,
            jobs=[(Job.Type.IMAGES_ENSURE, {"images": [image_entry(image)]})],
            options={"reference": image.reference},
        )
    logger.info("Image %s queued for host %s (operation %s)", image.pk, host.pk, operation.pk)
    return operation


def labs_using(reference: str, host: Host) -> list[str]:
    """Return the names of the deployed labs of ``host`` with a node on ``reference``."""
    return list(
        Lab.objects.filter(
            host=host, state__in=Lab.DEPLOYED_STATES, nodes__image_reference=reference
        )
        .distinct()
        .order_by("name")
        .values_list("name", flat=True)
    )


def check_remove(image: Image, host: Host) -> None:
    """Raise ``ImageTransferRefused`` when ``image`` cannot be removed from ``host``.

    Refused: no daemon on the host, or a deployed lab of the host has a node on the image
    reference (an image is removed only when no deployed lab uses it).
    """
    _check_host(host)
    labs = labs_using(image.reference, host)
    if labs:
        raise ImageTransferRefused(
            f"{image.reference} is used by deployed labs of {host.name}: {', '.join(labs)}."
        )


def remove_image(image: Image, host: Host, user=None) -> Operation:
    """Queue the removal of ``image`` from ``host``: an ``images.remove`` job.

    Refused as ``check_remove`` does; the daemon also answers ``in_use`` for an image Docker
    refuses to remove (used by a container outside NetStudio).
    """
    check_remove(image, host)
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host.pk).first()
        current = _active(Operation.Kind.IMAGE_REMOVE, host, image)
        if current is not None:
            return current
        operation = create_operation(
            Operation.Kind.IMAGE_REMOVE,
            host=host,
            image=image,
            user=user,
            jobs=[(Job.Type.IMAGES_REMOVE, {"images": [image_entry(image, download=False)]})],
            options={"reference": image.reference},
        )
    logger.info(
        "Removal of image %s queued for host %s (operation %s)", image.pk, host.pk, operation.pk
    )
    return operation
