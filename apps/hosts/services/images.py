"""The Images tab of the host page: the library compared with the host."""

from dataclasses import dataclass

from django.db.models import Q

from apps.catalog.models import Image
from apps.hosts.models import Host, HostImage
from apps.operations.models import Operation

#: Filters of the tab: every image, the ones on the host, the others.
SHOW_ALL = ""
SHOW_PRESENT = "present"
SHOW_MISSING = "missing"
SHOW_CHOICES = ((SHOW_ALL, "All"), (SHOW_PRESENT, "On this host"), (SHOW_MISSING, "Missing"))


@dataclass(frozen=True)
class HostImageRow:
    """One image of the tab: whether it is on the host, and the transfer in progress."""

    image: Image
    present: bool
    loaded_at: object
    #: ``image_push`` or ``image_remove`` while such an operation is queued or running.
    transfer: str

    @property
    def is_older_copy(self) -> bool:
        """True for a copy replaced in the library by a newer pull."""
        return not self.image.is_live


def host_image_rows(host: Host, search: str = "", show: str = SHOW_ALL) -> list[HostImageRow]:
    """Return the live ready images of the library, plus older copies still on ``host``."""
    present = {row.image_id: row for row in HostImage.objects.filter(host=host, present=True)}
    images = Image.objects.filter(status=Image.Status.READY).filter(
        Q(superseded_by__isnull=True) | Q(pk__in=present)
    )
    if search:
        images = images.filter(reference__icontains=search)
    transfers = dict(
        Operation.objects.filter(
            host=host,
            image__isnull=False,
            kind__in=[Operation.Kind.IMAGE_PUSH, Operation.Kind.IMAGE_REMOVE],
            status__in=Operation.ACTIVE_STATUSES,
        )
        .order_by("created_at")
        .values_list("image_id", "kind")
    )
    rows = []
    for image in images.order_by("reference", "-created_at"):
        row = present.get(image.pk)
        if (show == SHOW_PRESENT and row is None) or (show == SHOW_MISSING and row is not None):
            continue
        rows.append(
            HostImageRow(
                image=image,
                present=row is not None,
                loaded_at=row.loaded_at if row else None,
                transfer=transfers.get(image.pk, ""),
            )
        )
    return rows


def host_image_counts(host: Host) -> tuple[int, int]:
    """Return how many live library images are on ``host``, and how many there are."""
    live = Image.objects.live().filter(status=Image.Status.READY)
    on_host = live.filter(host_images__host=host, host_images__present=True).count()
    return on_host, live.count()
