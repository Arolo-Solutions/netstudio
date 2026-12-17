"""Which images of the library are on a host (``HostImage``).

Two sources: the ``images`` of the daemon inventory (the whole picture, every 5 min and on
demand) and the results of the ``images.ensure`` / ``images.remove`` jobs (one image at a
time, as soon as the job ends). An inventory image matches a library image on its reference
plus either the config digest (classic Docker image store) or the layer list (containerd
image store). The images of the last inventory are kept on the host
(``Host.inventory_images``): a library image that turns ready between two inventories (a pull
or an upload of an image the host already has) is matched against them at once, so the studio
does not warn "not on the host yet" for up to 5 min.
"""

import logging
from collections import defaultdict
from collections.abc import Iterable

from django.db import transaction
from django.utils import timezone

from apps.catalog.images.services.archive import diff_ids
from apps.catalog.models import Image
from apps.daemonapi.payloads import BadPayload, InventoryImage, read_inventory_images
from apps.hosts.models import Host, HostImage

logger = logging.getLogger(__name__)

#: Prefixes Docker may put before a Docker Hub reference; the library keeps them short.
_HUB_PREFIXES = ("docker.io/library/", "docker.io/", "index.docker.io/library/")


def normalize_reference(reference: str) -> str:
    """Return ``reference`` as the library spells it (Docker Hub images short)."""
    for prefix in _HUB_PREFIXES:
        if reference.startswith(prefix):
            return reference[len(prefix) :]
    return reference


def _matches(item: InventoryImage, image: Image) -> bool:
    """Return True when the inventory ``item`` is ``image`` (reference already equal)."""
    if item.id and item.id == image.image_id:
        return True
    return bool(item.layers) and list(item.layers) == diff_ids(image)


def images_in_inventory(items: Iterable[InventoryImage]) -> set[int]:
    """Return the ids of the library images (every ready copy) found in ``items``."""
    items = list(items)
    references = {normalize_reference(item.reference) for item in items}
    by_reference: dict[str, list[Image]] = defaultdict(list)
    for image in Image.objects.filter(status=Image.Status.READY, reference__in=references):
        by_reference[image.reference].append(image)
    found = set()
    for item in items:
        for image in by_reference.get(normalize_reference(item.reference), []):
            if _matches(item, image):
                found.add(image.pk)
    return found


def set_present(host: Host, image_ids: Iterable[int], present: bool, now=None) -> None:
    """Mark the images ``image_ids`` present (or not) on ``host``.

    ``loaded_at`` is set when an image arrives (was absent or unknown).
    """
    image_ids = set(image_ids)
    if not image_ids:
        return
    now = now or timezone.now()
    with transaction.atomic():
        rows = {
            row.image_id: row
            for row in HostImage.objects.select_for_update().filter(
                host=host, image_id__in=image_ids
            )
        }
        existing = set(Image.objects.filter(pk__in=image_ids).values_list("pk", flat=True))
        for image_id in image_ids & existing:
            row = rows.get(image_id)
            if row is None:
                loaded_at = now if present else None
                HostImage.objects.create(
                    host=host, image_id=image_id, present=present, loaded_at=loaded_at
                )
            elif row.present != present:
                row.present = present
                fields = ["present", "updated_at"]
                if present:
                    row.loaded_at = now
                    fields.append("loaded_at")
                row.save(update_fields=fields)


def apply_inventory_images(host: Host, items: Iterable[InventoryImage], now=None) -> None:
    """Make the ``HostImage`` rows of ``host`` match the images of its inventory."""
    items = list(items)
    found = images_in_inventory(items)
    with transaction.atomic():
        Host.objects.filter(pk=host.pk).update(
            inventory_images=[
                {"reference": i.reference, "id": i.id, "layers": list(i.layers)} for i in items
            ]
        )
        gone = set(
            HostImage.objects.filter(host=host, present=True)
            .exclude(image_id__in=found)
            .values_list("image_id", flat=True)
        )
        set_present(host, found, True, now)
        set_present(host, gone, False, now)
    logger.info("Host %s has %d library image(s), %d gone", host.pk, len(found), len(gone))


def match_new_image(image: Image, now=None) -> None:
    """Mark ``image``, just ready in the library, present on the hosts whose last inventory has it.

    Called after a pull or an upload adds a copy: without it, the copy stays "not on the host"
    until the next inventory of each host, even when the host already has it.
    """
    if image.status != Image.Status.READY:
        return
    for host in Host.objects.exclude(inventory_images=[]).only("pk", "inventory_images"):
        try:
            items = read_inventory_images(host.inventory_images)
        except BadPayload:
            logger.warning("Unreadable stored inventory images of host %s", host.pk)
            continue
        if any(
            normalize_reference(item.reference) == image.reference and _matches(item, image)
            for item in items
        ):
            set_present(host, [image.pk], True, now)
            logger.info("Image %s already on host %s (last inventory)", image.pk, host.pk)
