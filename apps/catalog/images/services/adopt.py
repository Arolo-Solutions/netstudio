"""Adopt the archives of the image store that no image names.

The library rows live in the database, the archives on the image volume. When the database is
recreated and the volume kept, every ``<pk>.tar`` of the store is an orphan: without this, the
start of a lab pulls the image again, the new row takes the pk 1, 2... and its archive
overwrites the orphan of the same name. ``adopt_archives`` runs at the start of the web
container (``manage.py adopt_image_archives``, ``deploy/entrypoint.sh``), after the migrations:

1. Each orphan ``<n>.tar`` of the store root older than ``MIN_AGE`` (an archive moved in by a
   transaction not committed yet is fresh, as for the orphan sweep) moves to ``.adopt/`` first,
   so a row created below can never be given the name of an orphan not handled yet.
2. Each file of ``.adopt/`` (those of an adoption cut short too) is read like an upload
   (``read_archive``: ``manifest.json``, one image, a name and a tag):
   - unreadable: moved to ``.orphans/``, never deleted;
   - the library already has the reference with the same image id: the file is deleted;
   - the library has the reference with another image id: moved to ``.orphans/`` (the library
     copy stays the live one);
   - otherwise a ``ready`` image is created, source Registry with its registry when the host of
     the reference is declared, else Upload, and the archive becomes ``<pk>.tar``.

What the archive does not hold is not restored: vendor, OS and model, who added it, the
registry digest (the update check reads it at the next pull).
"""

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from django.db import transaction

from apps.catalog.images.services.archive import archive_name
from apps.catalog.images.services.reference import find_registry, split_reference
from apps.catalog.images.services.upload import _ARCHIVE_NAME, UploadError, read_archive
from apps.catalog.models import DOCKER_HUB_URL, Image
from apps.daemonapi.services.host_images import match_new_image

logger = logging.getLogger(__name__)

#: Folder of the store where the orphans wait for their adoption.
ADOPT_DIR = ".adopt"
#: Folder of the store where the archives that cannot be adopted are kept.
ORPHANS_DIR = ".orphans"
#: An orphan younger than this may belong to a transaction not committed yet: left alone.
MIN_AGE = 10 * 60


@dataclass
class AdoptReport:
    """What ``adopt_archives`` did, one reference or file name per entry."""

    adopted: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    kept_aside: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        """One line for the container log."""
        return (
            f"{len(self.adopted)} adopted, {len(self.duplicates)} already in the library,"
            f" {len(self.kept_aside)} kept in {ORPHANS_DIR}/"
        )


def adopt_archives(store: Path | None = None, now: float | None = None) -> AdoptReport:
    """Adopt the orphan archives of ``store`` (the image store by default), see the module."""
    store = Path(store or settings.IMAGE_STORE)
    report = AdoptReport()
    if not store.is_dir():
        return report
    waiting = store / ADOPT_DIR
    named = set(Image.objects.exclude(archive_path="").values_list("archive_path", flat=True))
    cutoff = (now if now is not None else time.time()) - MIN_AGE
    for path in sorted(store.iterdir()):
        if not _ARCHIVE_NAME.fullmatch(path.name) or path.name in named or not path.is_file():
            continue
        if path.stat().st_mtime > cutoff:
            continue
        waiting.mkdir(exist_ok=True)
        os.replace(path, _free_name(waiting, path.name))
    if not waiting.is_dir():
        return report
    for path in sorted(waiting.iterdir()):
        if path.is_file():
            _adopt(store, path, report)
    return report


def _adopt(store: Path, path: Path, report: AdoptReport) -> None:
    """Adopt the archive ``path`` of ``.adopt/``, or delete it, or keep it aside."""
    try:
        repository, tag, image_id = read_archive(path)
    except UploadError as exc:
        _keep_aside(store, path, report, str(exc))
        return
    reference = f"{repository}:{tag}"
    live = Image.objects.live().filter(reference=reference, status=Image.Status.READY).first()
    if live is not None:
        if live.image_id == image_id:
            path.unlink()
            report.duplicates.append(reference)
            logger.info(
                "Archive %s holds %s, already in the library: deleted", path.name, reference
            )
        else:
            _keep_aside(store, path, report, f"{reference} is in the library with another image")
        return
    host, _name, _tag = split_reference(reference)
    registry = find_registry(host or DOCKER_HUB_URL)
    stored: Path | None = None
    try:
        with transaction.atomic():
            image = Image(
                repository=repository,
                tag=tag,
                image_id=image_id,
                size_bytes=path.stat().st_size,
                source=Image.Source.REGISTRY if registry else Image.Source.UPLOAD,
                registry=registry,
                status=Image.Status.READY,
            )
            image.save()
            image.archive_path = archive_name(image)
            stored = store / image.archive_path
            os.replace(path, stored)
            image.save(update_fields=["archive_path", "updated_at"])
            transaction.on_commit(lambda: match_new_image(image))
    except BaseException:
        if stored is not None and stored.exists():
            os.replace(stored, path)
        raise
    report.adopted.append(reference)
    logger.info("Archive %s adopted as %s (image %s)", path.name, reference, image.pk)


def _keep_aside(store: Path, path: Path, report: AdoptReport, reason: str) -> None:
    """Move ``path`` to ``.orphans/`` with its reason in the log."""
    aside = store / ORPHANS_DIR
    aside.mkdir(exist_ok=True)
    os.replace(path, _free_name(aside, path.name))
    report.kept_aside.append(path.name)
    logger.warning("Archive %s not adopted, kept in %s/: %s", path.name, ORPHANS_DIR, reason)


def _free_name(folder: Path, name: str) -> Path:
    """Return ``folder/name``, or ``folder/<stem>-<n>.tar`` when that file exists already."""
    target = folder / name
    count = 1
    while target.exists():
        target = folder / f"{Path(name).stem}-{count}.tar"
        count += 1
    return target
