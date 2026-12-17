"""Resumable upload of image archives.

Protocol, driven by ``static/js/upload.js``:

1. ``start_upload`` (``POST /images/uploads/``) creates the ``ImageUpload`` and its empty temp
   file under ``IMAGE_STORE/.uploads/``, or returns the upload of the same file by the same user
   still ``receiving``: selecting the same file again resumes it, even from another session.
2. ``write_chunk`` (``PUT /images/uploads/<id>/chunk?offset=N``) writes the request body at
   ``offset``, read from the stream by blocks (never ``request.body``). ``received_bytes`` moves
   only when the whole chunk (its ``Content-Length``) arrived; a short read leaves it where it
   was, and the next chunk at that offset overwrites the partial bytes. A wrong offset, or an
   upload no longer ``receiving``, raises ``UploadConflict``: the uploader resyncs from the
   state. The last chunk sets ``verifying`` and queues ``verify_upload`` (hashing a 5 GB file
   inside the request outlives the gunicorn timeout).
3. ``run_verify`` (Celery) reads ``manifest.json`` (name and tag, config digest), moves the file
   to ``IMAGE_STORE/<Image.pk>.tar`` (a rename: same filesystem) and creates the ``Image``. A
   reference already live in the library is superseded, as for a pull, unless the
   archive holds the same image, which is then kept and the upload dropped.

An upload left ``receiving`` with no chunk for ``ABANDONED_AFTER`` (24 h)
is abandoned: ``purge_abandoned_uploads`` (Celery beat, hourly) deletes its row and temp file,
any file of ``.uploads/`` that no upload names any more, and any archive ``<pk>.tar`` of the
store root older than 24 h that no image names (a transaction rolled back after the move).

A complete upload is an ``image_upload`` operation of the Activity: opened when the
last chunk arrives (an abandoned upload leaves no operation running forever), started at the
time of the first chunk, and finished by ``run_verify`` with the image or the reason.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import tarfile
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.template.defaultfilters import filesizeformat
from django.utils import timezone

from apps.catalog.images.services import activity
from apps.catalog.images.services.archive import archive_name
from apps.catalog.images.services.reference import InvalidReference, split_reference
from apps.catalog.models import Image, ImageUpload
from apps.daemonapi.services.host_images import match_new_image

logger = logging.getLogger(__name__)

#: Chunk size given to the uploader. Caddy buffers up to 65 MiB per chunk.
CHUNK_SIZE = 64 * 1024 * 1024
#: Largest archive accepted (the upload dialog says "up to 20 GB").
MAX_SIZE = 20 * 1024**3
#: Accepted file name endings (``docker save`` output, ``.tar`` or ``.tar.gz``).
EXTENSIONS = (".tar", ".tar.gz", ".tgz")
#: Directory of the partial archives, inside IMAGE_STORE (same filesystem as the store).
UPLOADS_DIR = ".uploads"
#: An upload still receiving with no chunk for this long is deleted.
ABANDONED_AFTER = timedelta(hours=24)
#: Bytes read from the request stream at a time.
READ_BLOCK = 1024 * 1024

_CONFIG_DIGEST = re.compile(r"([0-9a-f]{64})(?:\.json)?$")
#: Name of an archive of the store root (``archive_name``: ``<Image.pk>.tar``).
_ARCHIVE_NAME = re.compile(r"[0-9]+\.tar")


class UploadError(Exception):
    """A request or an archive refused; the message is shown to the administrator."""


class UploadConflict(Exception):
    """A chunk at the wrong offset, or for an upload no longer receiving (HTTP 409)."""


class ChunkIncomplete(Exception):
    """The connection dropped before the whole chunk arrived."""


def _store() -> Path:
    """The image store directory."""
    return Path(settings.IMAGE_STORE)


def temp_file(upload: ImageUpload) -> Path:
    """Absolute path of the partial archive of ``upload``."""
    return _store() / upload.temp_path


def _accepted(purpose: str) -> tuple[tuple[str, ...], int, str]:
    """File name endings, largest size and the refusal message of the name, per purpose."""
    if purpose == ImageUpload.Purpose.VENDOR_FILE:
        from apps.catalog.images.services.recipes import VENDOR_EXTENSIONS

        return (
            VENDOR_EXTENSIONS,
            settings.IMAGE_BUILD_MAX_VENDOR_GB * 1024**3,
            "Upload the vendor disk image: .qcow2, .vmdk, .img, or the vendor .zip.",
        )
    if purpose == ImageUpload.Purpose.BUILD_OUTPUT:
        return EXTENSIONS, settings.IMAGE_BUILD_MAX_ARCHIVE_GB * 1024**3, ""
    return EXTENSIONS, MAX_SIZE, "Upload a docker save archive: .tar or .tar.gz."


def start_upload(
    filename: str, size_bytes: int, user, purpose: str = ImageUpload.Purpose.ARCHIVE
) -> tuple[ImageUpload, bool]:
    """Return the upload of ``filename`` for ``user`` and whether it was just created.

    An upload of a file with the same name, size and purpose by the same user that is still
    ``receiving`` is returned as is, so the uploader resumes it. Raise ``UploadError`` for a
    name or a size the library does not accept.
    """
    if purpose not in (ImageUpload.Purpose.ARCHIVE, ImageUpload.Purpose.VENDOR_FILE):
        raise UploadError("Unknown upload purpose.")
    extensions, max_size, wrong_name = _accepted(purpose)
    filename = Path(str(filename or "")).name.strip()
    if not filename:
        what = "an archive" if purpose == ImageUpload.Purpose.ARCHIVE else "a file"
        raise UploadError(f"Choose {what} to upload.")
    if len(filename) > 255:
        raise UploadError("The file name is longer than 255 characters.")
    if not filename.lower().endswith(extensions):
        raise UploadError(wrong_name)
    if purpose == ImageUpload.Purpose.VENDOR_FILE:
        from apps.catalog.images.services.recipes import check_safe_name

        try:
            check_safe_name(filename)
        except ValueError as exc:
            raise UploadError(str(exc)) from exc
    if size_bytes <= 0:
        raise UploadError("The file is empty.")
    if size_bytes > max_size:
        raise UploadError(f"The file is larger than {max_size // 1024**3} GB.")
    existing = (
        ImageUpload.objects.filter(
            filename=filename,
            size_bytes=size_bytes,
            uploaded_by=user,
            purpose=purpose,
            status=ImageUpload.Status.RECEIVING,
        )
        .order_by("-created_at")
        .first()
    )
    if existing and temp_file(existing).is_file():
        logger.info("Upload %s of %s resumed at %s", existing.pk, filename, existing.received_bytes)
        return existing, False
    return new_upload(filename, size_bytes, user, purpose), True


def new_upload(filename: str, size_bytes: int, user, purpose: str) -> ImageUpload:
    """Create an upload of ``size_bytes`` with its empty temp file under ``.uploads/``."""
    (_store() / UPLOADS_DIR).mkdir(parents=True, exist_ok=True)
    relative = f"{UPLOADS_DIR}/{secrets.token_hex(12)}.part"
    (_store() / relative).touch()
    upload = ImageUpload.objects.create(
        filename=filename,
        size_bytes=size_bytes,
        chunk_size=CHUNK_SIZE,
        temp_path=relative,
        uploaded_by=user,
        purpose=purpose,
    )
    logger.info("Upload %s of %s started (%s, %s bytes)", upload.pk, filename, purpose, size_bytes)
    return upload


def unfinished_uploads(user, purpose: str = ImageUpload.Purpose.ARCHIVE) -> list[ImageUpload]:
    """Uploads of ``user`` stopped while receiving, that the same file can resume.

    Listed after a reload, when the uploader no longer knows them: selecting the same file
    resumes it (``start_upload``), "Discard" cancels it.
    """
    uploads = ImageUpload.objects.filter(
        uploaded_by=user, status=ImageUpload.Status.RECEIVING, purpose=purpose
    ).order_by("-created_at")
    return [upload for upload in uploads if temp_file(upload).is_file()]


def write_chunk(upload_pk: int, offset: int, length: int, stream: BinaryIO) -> ImageUpload:
    """Write a chunk of ``length`` bytes read from ``stream`` at ``offset``.

    The upload row stays locked while the chunk is written, so a chunk sent twice (a retry
    while the first request still runs) waits and then gets a conflict. Raise
    ``UploadConflict`` (wrong offset, not receiving), ``UploadError`` (bad length) or
    ``ChunkIncomplete`` (short read: ``received_bytes`` unchanged).
    """
    from apps.catalog.images.tasks import verify_upload  # here: the tasks module imports this one

    with transaction.atomic():
        upload = ImageUpload.objects.select_for_update().get(pk=upload_pk)
        if upload.status != ImageUpload.Status.RECEIVING or offset != upload.received_bytes:
            raise UploadConflict(upload)
        if length <= 0 or length > upload.chunk_size or offset + length > upload.size_bytes:
            raise UploadError(
                f"A chunk holds 1 to {upload.chunk_size} bytes and ends within the archive."
            )
        written = 0
        with open(temp_file(upload), "r+b") as out:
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
            logger.info("Upload %s: chunk at %s cut after %s bytes", upload.pk, offset, written)
            raise ChunkIncomplete(upload)
        upload.received_bytes = offset + length
        fields = ["received_bytes", "updated_at"]
        if upload.received_bytes == upload.size_bytes:
            upload.status = ImageUpload.Status.VERIFYING
            fields.append("status")
            if upload.purpose == ImageUpload.Purpose.ARCHIVE:
                _open_operation(upload)  # a build logs to its own operation
            transaction.on_commit(lambda: verify_upload.delay(upload.pk))
            logger.info("Upload %s of %s received, verifying", upload.pk, upload.filename)
        upload.save(update_fields=fields)
    return upload


def _open_operation(upload: ImageUpload) -> None:
    """Open the operation of a complete upload, running since the upload started."""
    operation = activity.open_operation(
        activity.UPLOAD,
        user=upload.uploaded_by,
        options={"upload": upload.pk, "filename": upload.filename},
    )
    activity.start(
        operation,
        f"upload of {upload.filename} started",
        f"archive received: {upload.size_bytes} bytes, reading its name and tag",
        now=upload.created_at,
    )


def cancel_upload(upload: ImageUpload) -> None:
    """Delete an upload that is receiving or failed, with its partial archive.

    Raise ``UploadConflict`` for an upload being verified or done.
    """
    with transaction.atomic():
        upload = ImageUpload.objects.select_for_update().get(pk=upload.pk)
        if upload.status not in (ImageUpload.Status.RECEIVING, ImageUpload.Status.FAILED):
            raise UploadConflict(upload)
        temp_file(upload).unlink(missing_ok=True)
        upload.delete()
    logger.info("Upload of %s cancelled", upload.filename)


def purge_abandoned_uploads(now=None) -> int:
    """Delete the uploads receiving with no chunk for 24 h, and their temp files.

    ``updated_at`` moves with every complete chunk, so an upload still being sent is kept. Each
    row is locked and checked again, so a chunk arriving meanwhile wins. Files of ``.uploads/``
    older than 24 h that no upload names (a row deleted while its file stayed) go too. Return
    the number of uploads deleted.
    """
    now = now or timezone.now()
    cutoff = now - ABANDONED_AFTER
    deleted = 0
    stale = ImageUpload.objects.filter(status=ImageUpload.Status.RECEIVING, updated_at__lt=cutoff)
    for pk in stale.values_list("pk", flat=True):
        with transaction.atomic():
            upload = stale.select_for_update(skip_locked=True).filter(pk=pk).first()
            if upload is None:
                continue
            path = temp_file(upload)
            upload.delete()
            transaction.on_commit(lambda path=path: path.unlink(missing_ok=True))
        deleted += 1
        logger.info("Abandoned upload %s of %s deleted", pk, upload.filename)
    deleted += _purge_vendor_files(cutoff)
    folder = _store() / UPLOADS_DIR
    if folder.is_dir():
        named = set(ImageUpload.objects.values_list("temp_path", flat=True))
        for path in folder.iterdir():
            relative = f"{UPLOADS_DIR}/{path.name}"
            if relative in named or not path.is_file():
                continue
            if path.stat().st_mtime < cutoff.timestamp():
                path.unlink(missing_ok=True)
                logger.info("Orphan upload file %s deleted", relative)
    _purge_orphan_archives(cutoff)
    return deleted


def _purge_vendor_files(cutoff) -> int:
    """Delete the vendor files of builds no build needs any more.

    A vendor file verified (or refused) more than 24 h ago goes, unless a build still running
    uses it or a build asked to keep it ("Keep the vendor file"). Return how many went.
    """
    from apps.catalog.models import ImageBuild  # here: the build models import nothing of this

    active = ImageBuild.objects.filter(
        vendor_upload=OuterRef("pk"), status__in=ImageBuild.ACTIVE_STATUSES
    )
    kept = ImageBuild.objects.filter(vendor_upload=OuterRef("pk"), keep_vendor_file=True)
    stale = ImageUpload.objects.filter(
        purpose=ImageUpload.Purpose.VENDOR_FILE,
        status__in=[ImageUpload.Status.DONE, ImageUpload.Status.FAILED],
        updated_at__lt=cutoff,
    ).exclude(Exists(active) | Exists(kept))
    deleted = 0
    for upload in stale:
        delete_upload_file(upload)
        deleted += 1
        logger.info("Vendor file %s of %s deleted: no build needs it", upload.pk, upload.filename)
    return deleted


def delete_upload_file(upload: ImageUpload) -> None:
    """Delete ``upload`` and its file (a vendor file no build needs any more)."""
    path = temp_file(upload)
    upload.delete()
    transaction.on_commit(lambda: path.unlink(missing_ok=True))


def _purge_orphan_archives(cutoff) -> None:
    """Delete the archives ``<pk>.tar`` of the store root that no image names, older than
    ``cutoff``: a transaction rolled back after the archive was moved in leaves one.

    The age keeps an archive moved in by a transaction not committed yet (its row is not
    visible): ``_finish`` sets the time of the archive it moves in to now.
    """
    store = _store()
    if not store.is_dir():
        return
    named = set(Image.objects.exclude(archive_path="").values_list("archive_path", flat=True))
    for path in store.iterdir():
        if not _ARCHIVE_NAME.fullmatch(path.name) or path.name in named or not path.is_file():
            continue
        if path.stat().st_mtime < cutoff.timestamp():
            path.unlink(missing_ok=True)
            logger.info("Orphan archive %s deleted: no image names it", path.name)


#: An upload ``verifying`` this long lost its task: reading a 20 GB archive takes minutes.
VERIFY_LOST_AFTER = timedelta(minutes=30)


def requeue_lost_verifications(now=None) -> list[int]:
    """Queue again the verification of the uploads a lost task left ``verifying`` (Celery beat).

    The archive is complete on disk, so it is verified again rather than failed; a run that
    overlaps a slow first one changes nothing once the first has ended (``_fail``). The
    archives of builds are left to ``sweep_builds``. Return the ids queued.
    """
    from apps.catalog.images.tasks import verify_upload  # here: the tasks module imports this one

    now = now or timezone.now()
    queued = []
    for upload in ImageUpload.objects.filter(
        status=ImageUpload.Status.VERIFYING, updated_at__lt=now - VERIFY_LOST_AFTER
    ).exclude(purpose=ImageUpload.Purpose.BUILD_OUTPUT):
        ImageUpload.objects.filter(pk=upload.pk).update(updated_at=now)
        verify_upload.delay(upload.pk)
        logger.info("Upload %s of %s: verification queued again", upload.pk, upload.filename)
        queued.append(upload.pk)
    return queued


def run_verify(upload_pk: int) -> ImageUpload | None:
    """Verify a complete upload and add its image to the library; None if nothing ran.

    A vendor file of a build is only hashed and kept (``verify_vendor_file``); the archive a
    build host sent back is verified like an uploaded one, and goes to the library as "Built".
    """
    upload = ImageUpload.objects.filter(pk=upload_pk).first()
    if upload is None or upload.status != ImageUpload.Status.VERIFYING:
        logger.info("Verification of upload %s skipped: not verifying", upload_pk)
        return None
    if upload.purpose == ImageUpload.Purpose.VENDOR_FILE:
        return verify_vendor_file(upload)
    path = temp_file(upload)
    try:
        size = path.stat().st_size
        if size != upload.size_bytes:
            raise UploadError(
                f"The server holds {size} bytes of the {upload.size_bytes} of the archive."
            )
        repository, tag, image_id = read_archive(path)
        return _finish(upload.pk, path, repository, tag, image_id, size)
    except UploadError as exc:
        logger.warning("Upload %s of %s refused: %s", upload.pk, upload.filename, exc)
        _fail(upload, str(exc))
    except Exception:
        logger.exception("Verification of upload %s failed", upload.pk)
        _fail(upload, "Unexpected error while reading the archive, see the server log.")
    finally:
        path.unlink(missing_ok=True)
    return upload


def verify_vendor_file(upload: ImageUpload) -> ImageUpload:
    """Hash a complete vendor file and mark it done; the file stays for the build.

    The file is licensed and large: it is kept only while a build needs it, or when the build
    says "Keep the vendor file" (``purge_abandoned_uploads`` removes the others after 24 h).
    """
    path = temp_file(upload)
    try:
        size = path.stat().st_size
        if size != upload.size_bytes:
            raise UploadError(f"The server holds {size} bytes of the {upload.size_bytes}.")
        digest = hashlib.sha256()
        with path.open("rb") as file:
            while block := file.read(READ_BLOCK * 8):
                digest.update(block)
    except (OSError, UploadError) as exc:
        logger.warning("Vendor file %s of %s refused: %s", upload.pk, upload.filename, exc)
        path.unlink(missing_ok=True)
        _fail(upload, str(exc) if isinstance(exc, UploadError) else "The file cannot be read.")
        return upload
    upload.sha256 = digest.hexdigest()
    upload.status = ImageUpload.Status.DONE
    upload.status_message = ""
    upload.save(update_fields=["sha256", "status", "status_message", "updated_at"])
    logger.info(
        "Vendor file %s of %s received: sha256 %s", upload.pk, upload.filename, upload.sha256
    )
    return upload


def read_archive(path: Path) -> tuple[str, str, str]:
    """Return ``(repository, tag, image_id)`` from the ``manifest.json`` of a docker-archive.

    ``.tar.gz`` archives are read as they are (``tarfile`` detects the compression). Refuse an
    archive without a manifest, with several images, or without a name and tag.
    """
    try:
        with tarfile.open(path, "r:*") as tar:
            member = tar.extractfile("manifest.json")
            manifest = json.load(member) if member else None
    except (tarfile.TarError, KeyError, ValueError, OSError, EOFError) as exc:
        raise UploadError(
            "Not a docker save archive: no readable manifest.json in the file."
        ) from exc
    if not isinstance(manifest, list) or not manifest or not isinstance(manifest[0], dict):
        raise UploadError("The archive has no image in its manifest.json.")
    if len(manifest) > 1:
        raise UploadError(f"The archive holds {len(manifest)} images: save one image per archive.")
    entry = manifest[0]
    match = _CONFIG_DIGEST.search(str(entry.get("Config", "")))
    if not match:
        raise UploadError("The archive does not name its image config.")
    tags = entry.get("RepoTags") or []
    if not isinstance(tags, list) or not tags or not isinstance(tags[0], str):
        raise UploadError("The archive has no name and tag: save it with docker save <name>:<tag>.")
    try:
        host, name, tag = split_reference(tags[0])
    except InvalidReference as exc:
        raise UploadError(f"The archive is tagged {tags[0]}: {exc}") from exc
    if not name or not tag:
        raise UploadError(f"The archive is tagged {tags[0]}, without a tag.")
    repository = f"{host}/{name}" if host else name
    return repository, tag, f"sha256:{match.group(1)}"


def _finish(
    upload_pk: int, path: Path, repository: str, tag: str, image_id: str, size: int
) -> ImageUpload | None:
    """Store the archive, create the image (superseding a live copy) and close the upload.

    The archive moves into the store inside the transaction; if the transaction rolls back,
    the moved archive is deleted, so no ``<pk>.tar`` stays without its row.
    """
    stored: Path | None = None
    committed = False

    def mark_committed() -> None:
        nonlocal committed
        committed = True

    try:
        with transaction.atomic():
            upload = ImageUpload.objects.select_for_update().filter(pk=upload_pk).first()
            if upload is None or upload.status != ImageUpload.Status.VERIFYING:
                return None
            reference = f"{repository}:{tag}"
            built = upload.purpose == ImageUpload.Purpose.BUILD_OUTPUT
            build = upload.output_builds.first() if built else None
            if built and (build is None or build.target_reference != reference):
                expected = build.target_reference if build else "a build"
                raise UploadError(f"The archive holds {reference}, the build makes {expected}.")
            live = (
                Image.objects.select_for_update()
                .live()
                .filter(reference=reference, status=Image.Status.READY)
                .first()
            )
            if live and live.image_id == image_id:
                image = live
                logger.info("Upload %s holds %s, already in the library", upload.pk, reference)
            else:
                image = Image(
                    repository=repository,
                    tag=tag,
                    image_id=image_id,
                    size_bytes=size,
                    source=Image.Source.BUILD if built else Image.Source.UPLOAD,
                    added_by=upload.uploaded_by,
                    # A second ready copy of a live reference breaks the uniqueness: the new one
                    # turns ready through supersede(), in the same transaction (as a re-pull).
                    status=Image.Status.PULLING if live else Image.Status.READY,
                )
                image.save()
                # Named per row (its pk), so another row with the same image id keeps its archive.
                image.archive_path = archive_name(image)
                stored = _store() / image.archive_path
                os.replace(path, stored)
                # Fresh: the orphan sweep keeps it until its row is visible.
                os.utime(stored)
                transaction.on_commit(mark_committed)
                image.save(update_fields=["archive_path", "updated_at"])
                if live:
                    live.supersede(image)
                transaction.on_commit(lambda: match_new_image(image))
                logger.info(
                    "Upload %s added %s (%s, %s bytes)", upload.pk, reference, image_id, size
                )
            upload.image = image
            upload.status = ImageUpload.Status.DONE
            upload.status_message = ""
            upload.save(update_fields=["image", "status", "status_message", "updated_at"])
            same = image.pk == (live.pk if live else None)
            if build is not None:
                from apps.catalog.images.services import build as builds  # imports this module

                builds.output_verified(build, image, replaced=bool(live and not same))
                return upload
            added = "already in the library" if same else "added"
            activity.succeed(
                activity.upload_operation(upload.pk),
                f"{reference} {added} from {upload.filename}: "
                f"{image.short_id}, {filesizeformat(size)}"
                + (", replaces the previous copy" if live and not same else ""),
                image=image,
            )
        return upload
    except BaseException:
        if stored is not None and not committed:
            stored.unlink(missing_ok=True)
            logger.warning("Upload %s rolled back: archive %s removed", upload_pk, stored.name)
        raise


def _fail(upload: ImageUpload, message: str) -> None:
    """Mark ``upload`` failed with ``message``, and its operation (or build) with it.

    Only while it is still ``verifying``: a run queued again by the sweep fails on the file
    the first run moved, and must not undo what the first run did.
    """
    with transaction.atomic():
        current = ImageUpload.objects.select_for_update().filter(pk=upload.pk).first()
        if current is None or current.status != ImageUpload.Status.VERIFYING:
            logger.info("Upload %s no longer verifying: failure dropped (%s)", upload.pk, message)
            return
        upload.status = ImageUpload.Status.FAILED
        upload.status_message = message[:255]
        upload.save(update_fields=["status", "status_message", "updated_at"])
    if upload.purpose == ImageUpload.Purpose.BUILD_OUTPUT:
        from apps.catalog.images.services import build as builds  # imports this module

        for build in upload.output_builds.all():
            builds.fail_build(build.pk, f"The archive of the build was refused: {message}")
        return
    activity.fail(activity.upload_operation(upload.pk), f"Upload of {upload.filename}: {message}")
