"""The volume archives of a lab move, relayed by NetStudio.

The source host uploads the tar of a volume in chunks, as a build host uploads its archive
(``POST`` then ``PUT /daemon/v1/volume-archives/<id>``); the target host downloads it with
``GET``, served from the image store like an image archive (X-Accel behind Caddy, Range).
A daemon reaches an archive only while it holds the job of the move that names it:
``volume.export`` on the source host, ``volume.import`` on the target host.
"""

import logging
import secrets
from pathlib import Path
from typing import BinaryIO

from django.conf import settings
from django.db import transaction

from apps.catalog.images.services.upload import CHUNK_SIZE, MAX_SIZE, READ_BLOCK
from apps.hosts.models import Host
from apps.labs.models import NodeVolume, VolumeArchive
from apps.operations.models import Job, Operation

logger = logging.getLogger(__name__)

#: Folder of the archives in the image store (served by Caddy under the image prefix).
MOVES_DIR = ".volume-moves"


class ArchiveError(Exception):
    """A size or a chunk the archive cannot take."""


class ArchiveConflict(Exception):
    """A chunk at another offset than ``received_bytes``, or an archive already received."""


class ChunkIncomplete(Exception):
    """The connection dropped before the whole chunk arrived."""


def archive_file(archive: VolumeArchive) -> Path:
    """Absolute path of the tar of ``archive``."""
    return Path(settings.IMAGE_STORE) / archive.temp_path


def new_archive(
    operation: Operation, volume: NodeVolume, source: Host, target: Host
) -> VolumeArchive:
    """Create the archive row of ``volume`` for a move from ``source`` to ``target``."""
    return VolumeArchive.objects.create(
        operation=operation,
        volume=volume,
        source_host=source,
        target_host=target,
        chunk_size=CHUNK_SIZE,
    )


def _held(host: Host, archive_id: int, job_type: str, side: str) -> VolumeArchive | None:
    """The archive ``archive_id`` when ``host`` is its ``side`` and holds its ``job_type`` job."""
    archive = VolumeArchive.objects.filter(pk=archive_id, **{side: host}).first()
    if archive is None:
        return None
    held = archive.operation.jobs.filter(
        host=host, type=job_type, status__in=Job.HELD_STATUSES, payload__archive_id=archive.pk
    )
    return archive if held.exists() else None


def held_for_export(host: Host, archive_id: int) -> VolumeArchive | None:
    """The archive the source ``host`` uploads now (its ``volume.export`` job is held)."""
    return _held(host, archive_id, Job.Type.VOLUME_EXPORT, "source_host")


def held_for_import(host: Host, archive_id: int) -> VolumeArchive | None:
    """The received archive the target ``host`` downloads now (``volume.import`` held)."""
    archive = _held(host, archive_id, Job.Type.VOLUME_IMPORT, "target_host")
    if archive is None or archive.status != VolumeArchive.Status.RECEIVED:
        return None
    return archive


def start_upload(archive: VolumeArchive, size_bytes: int) -> tuple[VolumeArchive, bool]:
    """Start the upload of ``size_bytes``, or return the one under way for that size.

    A new start (another size, or the file lost) begins again from 0. Return the archive and
    whether the upload was (re)started. Raise ``ArchiveError`` for a size out of bounds.
    """
    if size_bytes <= 0 or size_bytes > MAX_SIZE:
        raise ArchiveError(f"The archive must hold 1 byte to {MAX_SIZE // 1024**3} GB.")
    with transaction.atomic():
        archive = VolumeArchive.objects.select_for_update().get(pk=archive.pk)
        if archive.size_bytes == size_bytes and archive.temp_path:
            if archive.status == VolumeArchive.Status.RECEIVED:
                # The answer to the last chunk was lost: the daemon learns it is all in.
                return archive, False
            if archive_file(archive).is_file():
                return archive, False
        if archive.temp_path:
            archive_file(archive).unlink(missing_ok=True)
        folder = Path(settings.IMAGE_STORE) / MOVES_DIR
        folder.mkdir(parents=True, exist_ok=True)
        archive.temp_path = f"{MOVES_DIR}/{archive.pk}-{secrets.token_hex(8)}.tar"
        archive_file(archive).touch()
        archive.size_bytes = size_bytes
        archive.received_bytes = 0
        archive.status = VolumeArchive.Status.RECEIVING
        archive.save(
            update_fields=["temp_path", "size_bytes", "received_bytes", "status", "updated_at"]
        )
    logger.info("Volume archive %s: upload of %s bytes started", archive.pk, size_bytes)
    return archive, True


def write_chunk(archive_pk: int, offset: int, length: int, stream: BinaryIO) -> VolumeArchive:
    """Write a chunk of ``length`` bytes read from ``stream`` at ``offset``.

    The row stays locked while the chunk is written, as for an image upload. Raise
    ``ArchiveConflict`` (wrong offset, not receiving), ``ArchiveError`` (bad length) or
    ``ChunkIncomplete`` (short read: ``received_bytes`` unchanged).
    """
    with transaction.atomic():
        archive = VolumeArchive.objects.select_for_update().get(pk=archive_pk)
        if (
            archive.status != VolumeArchive.Status.RECEIVING
            or archive.size_bytes is None
            or offset != archive.received_bytes
        ):
            raise ArchiveConflict(archive)
        if length <= 0 or length > archive.chunk_size or offset + length > archive.size_bytes:
            raise ArchiveError(
                f"A chunk holds 1 to {archive.chunk_size} bytes and ends within the archive."
            )
        written = 0
        with open(archive_file(archive), "r+b") as out:
            out.seek(offset)
            while written < length:
                try:
                    block = stream.read(min(READ_BLOCK, length - written))
                except OSError:  # gunicorn raises on a connection reset inside the body
                    block = b""
                if not block:
                    break
                out.write(block)
                written += len(block)
        if written < length:
            logger.info("Volume archive %s: chunk at %s cut after %s", archive.pk, offset, written)
            raise ChunkIncomplete(archive)
        archive.received_bytes = offset + length
        fields = ["received_bytes", "updated_at"]
        if archive.received_bytes == archive.size_bytes:
            archive.status = VolumeArchive.Status.RECEIVED
            fields.append("status")
            logger.info("Volume archive %s received: %s bytes", archive.pk, archive.size_bytes)
        archive.save(update_fields=fields)
    return archive


def drop_file(archive: VolumeArchive) -> None:
    """Delete the tar of an imported ``archive`` and keep its row until the move ends: the row
    says the volume on the target host is the lab's (not an orphan)."""
    if archive.temp_path:
        archive_file(archive).unlink(missing_ok=True)
    VolumeArchive.objects.filter(pk=archive.pk).update(temp_path="")


def delete_archive(archive: VolumeArchive) -> None:
    """Delete ``archive`` and its file (end of the move, or its rollback)."""
    if archive.temp_path:
        archive_file(archive).unlink(missing_ok=True)
    archive.delete()
