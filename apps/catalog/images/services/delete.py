"""Delete an image from the library ("Delete" row action).

Refused while a template or a lab names the reference, while a pull of the
reference runs, and while a host holds a copy or a transfer of one is queued or running: the
image must leave the hosts first (host page, Images tab), so no host keeps an image NetStudio
no longer knows. Deleting removes the live row and every
older copy of the reference (superseded rows), then their archives once committed.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.db import transaction

from apps.catalog.images.services.library import hosts_by_reference, usage_counts
from apps.catalog.models import Image
from apps.core import events

logger = logging.getLogger(__name__)


class DeleteRefused(Exception):
    """The image cannot be deleted; the message says why and what to do."""


@dataclass(frozen=True)
class DeletePlan:
    """What a delete removes: the rows of the reference and the space freed."""

    image: Image
    copies: list[Image]
    freed_bytes: int


def _copies(image: Image) -> list[Image]:
    """The live row and the older copies of its reference, oldest first (``PROTECT`` order)."""
    older = list(
        Image.objects.filter(reference=image.reference, superseded_by__isnull=False).order_by(
            "created_at", "pk"
        )
    )
    return [*older, image]


def _active_transfers(images: list[Image]) -> int:
    """Number of push or remove operations of ``images`` still queued or running."""
    from apps.operations.models import Operation

    return Operation.objects.filter(
        image__in=images,
        kind__in=[Operation.Kind.IMAGE_PUSH, Operation.Kind.IMAGE_REMOVE],
        status__in=Operation.ACTIVE_STATUSES,
    ).count()


def refusal(image: Image) -> str:
    """Return why ``image`` cannot be deleted, or "" when it can."""
    if not image.is_live:
        return "Only the live copy of an image can be deleted."
    if image.status == Image.Status.PULLING:
        return f"{image.reference} is being pulled: wait for the pull to end."
    used = usage_counts([image.reference])[image.reference]
    if used:
        plural = "s" if used > 1 else ""
        return f"Used by {used} template{plural} or lab{plural}: cannot be deleted."
    hosts = hosts_by_reference([image.reference])[image.reference]
    if hosts:
        where = "these hosts" if len(hosts) > 1 else "the host"
        return f"On {', '.join(hosts)}: remove it from {where} first (host page, Images tab)."
    if _active_transfers(_copies(image)):
        return f"A transfer of {image.reference} to a host is running: wait for it to end."
    return ""


def plan(image: Image) -> DeletePlan:
    """Return what deleting ``image`` removes (for the confirmation)."""
    copies = _copies(image)
    freed = sum(copy.size_bytes for copy in copies if copy.status == Image.Status.READY)
    return DeletePlan(image=image, copies=copies, freed_bytes=freed)


def delete_image(image: Image) -> DeletePlan:
    """Delete ``image`` and its older copies with their archives; raise ``DeleteRefused``."""
    with transaction.atomic():
        locked = Image.objects.select_for_update().filter(pk=image.pk).first()
        if locked is None:
            raise DeleteRefused(f"{image.reference} is no longer in the library.")
        image = locked
        reason = refusal(image)
        if reason:
            raise DeleteRefused(reason)
        done = plan(image)
        archives = {copy.archive_path for copy in done.copies if copy.archive_path}
        for copy in done.copies:
            copy.delete()
        # Two rows never share an archive (named per row), but keep any archive
        # another row still names.
        kept = set(
            Image.objects.filter(archive_path__in=archives).values_list("archive_path", flat=True)
        )
        events.record("image.deleted", f"Image {image.reference}")
        transaction.on_commit(lambda: _remove_archives(archives - kept))
    logger.info(
        "Image %s deleted with %d older cop(ies), %s bytes freed",
        done.image.reference,
        len(done.copies) - 1,
        done.freed_bytes,
    )
    return done


def _remove_archives(names: set[str]) -> None:
    """Remove archive files from the store (a missing file is already gone)."""
    store = Path(settings.IMAGE_STORE)
    for name in names:
        path = (store / name).resolve()
        if path.parent != store.resolve():
            logger.warning("Archive %s is outside the image store: not removed", name)
            continue
        path.unlink(missing_ok=True)
