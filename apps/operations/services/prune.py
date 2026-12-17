"""Free disk space on a host ("Disk" panel, jobs ``host.disk_usage`` and ``host.prune``).

The administrator opens "Free disk space": NetStudio asks the daemon what can be freed
(``read_disk_usage``, operation ``host_disk_usage``), shows each type with its size
(``disk_report``), then queues the prune of the chosen types (``prune_host``, operation
``host_prune``). What NetStudio keeps whatever is chosen, sent as ``keep_image_ids``: the images
of the labs of the host. The images of the library are kept too unless their type is chosen.
The daemon never touches a running container, a container of a lab (managed or not), an image
any container uses, nor a volume (``daemon/internal/jobs/prune.go``).
"""

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import Image
from apps.hosts.models import Host
from apps.labs.models import Node
from apps.operations.models import Job, Operation
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)

#: A disk usage read this recently is shown again rather than asked for once more.
USAGE_FRESH = timedelta(minutes=2)
#: The types of the prune, in the order of the dialog, with their default.
BUILD_CACHE = "build_cache"
UNUSED_IMAGES = "unused_images"
STOPPED_CONTAINERS = "stopped_containers"
LIBRARY_IMAGES = "library_images"
DEFAULT_CHOICES = (BUILD_CACHE, UNUSED_IMAGES)
CHOICE_KEYS = (BUILD_CACHE, UNUSED_IMAGES, STOPPED_CONTAINERS, LIBRARY_IMAGES)


class PruneRefused(Exception):
    """The prune cannot be queued; the message says why."""


def read_disk_usage(host: Host, user=None) -> Operation:
    """Ask the daemon of ``host`` what can be freed: a ``host.disk_usage`` job.

    One still queued or running, or one that succeeded less than ``USAGE_FRESH`` ago, is
    reused. The job waits in the host queue while the host is offline.
    """
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host.pk).first()
        reads = Operation.objects.filter(host=host, kind=Operation.Kind.HOST_DISK_USAGE)
        current = reads.filter(status__in=Operation.ACTIVE_STATUSES).order_by("-id").first()
        if current is None:
            current = (
                reads.filter(
                    status=Operation.Status.SUCCEEDED,
                    finished_at__gt=timezone.now() - USAGE_FRESH,
                )
                .order_by("-id")
                .first()
            )
        if current is not None:
            return current
        return create_operation(
            Operation.Kind.HOST_DISK_USAGE,
            host=host,
            user=user,
            jobs=[(Job.Type.HOST_DISK_USAGE, {})],
        )


def active_prune(host: Host) -> Operation | None:
    """Return the prune of ``host`` still queued or running, if any."""
    return (
        Operation.objects.filter(
            host=host, kind=Operation.Kind.HOST_PRUNE, status__in=Operation.ACTIVE_STATUSES
        )
        .order_by("-id")
        .first()
    )


def last_prune(host: Host) -> Operation | None:
    """Return the last prune of ``host``, for the Disk panel."""
    return (
        Operation.objects.filter(host=host, kind=Operation.Kind.HOST_PRUNE).order_by("-id").first()
    )


def image_ids(host: Host) -> tuple[set[str], set[str]]:
    """Return the Docker image ids on ``host`` of the library, and of the labs of the host.

    From the last inventory (one item per reference, ``id`` as Docker gives it) and
    the config digest of the library images, so both image stores match.
    """
    by_reference: dict[str, str] = {
        item["reference"]: item["id"]
        for item in host.inventory_images
        if isinstance(item, dict) and item.get("reference") and item.get("id")
    }
    library = Image.objects.filter(host_images__host=host, host_images__present=True)
    library_ids = {image.image_id for image in library if image.image_id}
    library_ids |= {by_reference[i.reference] for i in library if i.reference in by_reference}
    references = set(Node.objects.filter(lab__host=host).values_list("image_reference", flat=True))
    lab_ids = {by_reference[ref] for ref in references if ref in by_reference}
    lab_ids |= {
        image_id
        for image_id in Image.objects.filter(reference__in=references).values_list(
            "image_id", flat=True
        )
        if image_id
    }
    return library_ids, lab_ids


@dataclass
class PruneChoice:
    """One type of the dialog: what it frees, how much, and the names it would remove."""

    key: str
    label: str
    help: str
    size_bytes: int
    checked: bool
    names: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DiskReport:
    """What the dialog shows, from the result of ``host.disk_usage``."""

    choices: list[PruneChoice]
    kept: list[str]

    @property
    def total(self) -> int:
        """Return the bytes the checked-by-default types would free."""
        return sum(choice.size_bytes for choice in self.choices if choice.checked)


def _list(value: Any) -> list:
    """Return ``value`` when it is a list, else an empty list."""
    return value if isinstance(value, list) else []


def _size(value: Any) -> int:
    """Return ``value`` as a size in bytes (0 when it is not one)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _image_name(group: dict) -> str:
    """Return the first reference of an image group, else its short id."""
    references = [ref for ref in _list(group.get("references")) if isinstance(ref, str)]
    if references:
        return references[0]
    ids = [i for i in _list(group.get("ids")) if isinstance(i, str)]
    return ids[0][:19] if ids else "image"


def disk_report(host: Host, result: dict) -> DiskReport:
    """Sort the result of ``host.disk_usage`` into the four types of the dialog."""
    library_ids, lab_ids = image_ids(host)
    unused, library, kept = [], [], []
    for group in _list(result.get("images")):
        if not isinstance(group, dict):
            continue
        ids = {i for i in _list(group.get("ids")) if isinstance(i, str)}
        if _list(group.get("containers")) or ids & lab_ids:
            kept.append(_image_name(group))
        elif ids & library_ids:
            library.append(group)
        else:
            unused.append(group)
    stopped = [
        item
        for item in _list(result.get("containers"))
        if isinstance(item, dict) and item.get("prunable") is True
    ]
    cache = result.get("build_cache") if isinstance(result.get("build_cache"), dict) else {}
    entries = cache.get("entries") if isinstance(cache.get("entries"), int) else 0
    choices = [
        PruneChoice(
            BUILD_CACHE,
            "Build cache",
            f"docker builder prune -a: {entries} entr{'y' if entries == 1 else 'ies'}"
            " of image builds.",
            _size(cache.get("reclaimable_bytes")),
            True,
        ),
        PruneChoice(
            UNUSED_IMAGES,
            "Unused images",
            "Images no container uses, not in the NetStudio library.",
            sum(_size(group.get("size_bytes")) for group in unused),
            True,
            [_image_name(group) for group in unused],
        ),
        PruneChoice(
            STOPPED_CONTAINERS,
            "Stopped containers",
            "Containers that do not run, of no lab and not created by NetStudio.",
            sum(_size(item.get("size_bytes")) for item in stopped),
            False,
            [str(item.get("name") or item.get("id")) for item in stopped],
        ),
        PruneChoice(
            LIBRARY_IMAGES,
            "Library images no lab uses",
            "Images of the NetStudio library no lab of this host uses. They come back by"
            " transfer at the next start of a lab that needs them.",
            sum(_size(group.get("size_bytes")) for group in library),
            False,
            [_image_name(group) for group in library],
        ),
    ]
    return DiskReport(choices, kept)


def prune_payload(host: Host, chosen: set[str]) -> dict[str, Any]:
    """Return the payload of ``host.prune`` for the ``chosen`` types."""
    library_ids, lab_ids = image_ids(host)
    keep = set(lab_ids)
    remove: set[str] = set()
    if LIBRARY_IMAGES in chosen:
        remove = library_ids - lab_ids
    else:
        keep |= library_ids
    return {
        "build_cache": BUILD_CACHE in chosen,
        "unused_images": UNUSED_IMAGES in chosen,
        "stopped_containers": STOPPED_CONTAINERS in chosen,
        "keep_image_ids": sorted(keep),
        "remove_image_ids": sorted(remove),
    }


CHOICE_TEXT = {
    BUILD_CACHE: "build cache",
    UNUSED_IMAGES: "unused images",
    STOPPED_CONTAINERS: "stopped containers",
    LIBRARY_IMAGES: "library images no lab uses",
}


def prune_host(host: Host, user, chosen: set[str]) -> Operation:
    """Queue the prune of the ``chosen`` types on ``host``: operation ``host_prune``.

    Administrators only (the host page). Refused without a type, while another prune of the
    host is queued or running, or while an image build runs on it (its image is unused until
    NetStudio records it, its build cache in use). The job waits in the host queue while it is
    offline.
    """
    chosen = {key for key in chosen if key in CHOICE_KEYS}
    if not chosen:
        raise PruneRefused("Choose at least one type of data to free.")
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host.pk).first()
        if active_prune(host) is not None:
            raise PruneRefused("A prune of this host is already queued or running.")
        if Operation.objects.filter(
            host=host, kind=Operation.Kind.IMAGE_BUILD, status__in=Operation.ACTIVE_STATUSES
        ).exists():
            raise PruneRefused("An image build runs on this host: free disk space once it ends.")
        payload = prune_payload(host, chosen)
        operation = create_operation(
            Operation.Kind.HOST_PRUNE,
            host=host,
            user=user,
            jobs=[(Job.Type.HOST_PRUNE, payload)],
            options={"choices": [key for key in CHOICE_KEYS if key in chosen]},
        )
        who = user.get_username() if user is not None else "NetStudio"
        types = ", ".join(CHOICE_TEXT[key] for key in CHOICE_KEYS if key in chosen)
        operation.append_log([f"Free disk space asked by {who}: {types}."])
    logger.info("Host %s: prune of %s queued (operation %s)", host.pk, sorted(chosen), operation.pk)
    return operation
