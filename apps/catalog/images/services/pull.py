"""Pull an image from a declared registry with skopeo.

``start_pull`` creates the ``Image`` row (``pulling``) and queues the Celery task; the task
calls ``run_pull``, which:

1. runs ``skopeo copy --tmpdir <work>/blobs --override-os linux --override-arch <IMAGE_ARCH>
   docker://<source> docker-archive:<work>/image.tar:<reference>`` in a work directory of
   ``IMAGE_STORE/.pulls/``. While it runs, the bytes written there (layers being fetched in
   ``blobs``, then the archive) are the pull progress: stored in ``size_bytes`` of the
   ``pulling`` row for the library table, and given to ``on_progress`` (the start log);
2. reads ``image_id`` (the config digest) from the archive ``manifest.json``;
3. runs ``skopeo inspect --format '{{.Digest}}'`` for ``manifest_digest`` (the top-level
   digest, the index of a multi-arch image);
4. moves the archive to ``IMAGE_STORE/<Image.pk>.tar`` (same filesystem: a rename) and marks
   the image ``ready``. When a live copy of the reference exists, the new copy supersedes it
   (``Image.supersede``); when the registry gives the same image again, the new row is dropped
   and the live copy kept.

Each pull is an ``image_pull`` operation of the Activity, opened by ``start_pull`` and
finished by ``run_pull`` with its log (``apps.catalog.images.services.activity``).

Credentials go to skopeo through an auth file written 0600 in a temporary directory and deleted
afterwards: never on the command line, never in the log. Anonymous registries get
``--no-creds`` so the server's own Docker login is never used.
"""

import base64
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.template.defaultfilters import filesizeformat
from django.utils import timezone

from apps.catalog.images.services import activity
from apps.catalog.images.services import registry as client
from apps.catalog.images.services.archive import archive_name
from apps.catalog.images.services.reference import PullTarget
from apps.catalog.models import Image
from apps.daemonapi.services.host_images import match_new_image

logger = logging.getLogger(__name__)

#: Seconds a skopeo copy may take (a 5 GB vendor image on a slow link), then an inspect.
COPY_TIMEOUT = 3600
INSPECT_TIMEOUT = 120
#: A pull still ``pulling`` after this long lost its worker: a new pull of it may start.
STALE_AFTER = timedelta(seconds=COPY_TIMEOUT + INSPECT_TIMEOUT + 300)
#: Directory of the archives being pulled, inside IMAGE_STORE (same filesystem as the store).
PULLS_DIR = ".pulls"
#: A work directory of ``PULLS_DIR`` untouched for this long, whose pull is not running any
#: more (worker killed during ``skopeo copy``), is removed by ``sweep_partial_pulls``.
SWEEP_AFTER = timedelta(hours=3)
#: Seconds between two reads of the bytes a running ``skopeo copy`` has written.
PROGRESS_INTERVAL = 2.0

#: ``on_progress(done_bytes, expected_bytes)`` of ``run_pull``; ``expected_bytes`` is the size
#: of the copy already in the library (0 for a first pull: unknown, skopeo does not say).
ProgressCallback = Callable[[int, int], None]

_CONFIG_DIGEST = re.compile(r"([0-9a-f]{64})(?:\.json)?$")
_SKOPEO_MSG = re.compile(r'msg="((?:[^"\\]|\\.)*)"')


class PullError(Exception):
    """A pull that failed; the message is shown in the library (no secret in it)."""


class PullInProgress(Exception):
    """A pull of the same reference is already running."""


def start_pull(target: PullTarget, user, *, queue: bool = True) -> Image:
    """Create the ``pulling`` image of ``target`` and queue its pull once committed.

    Earlier failed pulls of the reference are removed (the new attempt replaces them). Raise
    ``PullInProgress`` when a pull of the reference is still running. With ``queue`` False the
    pull is not queued: the caller, already in a Celery task (the image updates of a lab start),
    runs ``run_pull`` itself.
    """
    from apps.catalog.images.tasks import pull_image  # here: the tasks module imports this one

    reference = target.reference
    with transaction.atomic():
        running = Image.objects.select_for_update().filter(
            reference=reference, status=Image.Status.PULLING
        )
        stale_before = timezone.now() - STALE_AFTER
        for image in running:
            if image.created_at > stale_before:
                raise PullInProgress(reference)
            _fail(image, "The pull stopped without an answer (worker restarted).")
        Image.objects.filter(
            reference=reference, status=Image.Status.FAILED, superseded_by__isnull=True
        ).delete()
        image = Image.objects.create(
            repository=target.image_repository,
            tag=target.tag,
            source=Image.Source.REGISTRY,
            registry=target.registry,
            status=Image.Status.PULLING,
            added_by=user,
        )
        activity.open_operation(
            activity.PULL,
            image=image,
            user=user,
            options={"reference": reference, "registry": target.registry.name},
        )
        if queue:
            transaction.on_commit(lambda: pull_image.delay(image.pk))
    logger.info("Pull of %s from %s queued (image %s)", reference, target.registry.url, image.pk)
    return image


def run_pull(image_pk: int, on_progress: ProgressCallback | None = None) -> Image | None:
    """Pull the archive of a ``pulling`` image; return the live image, None if nothing ran.

    ``on_progress`` is called with the bytes written so far each time they grow.
    """
    image = Image.objects.select_related("registry").filter(pk=image_pk).first()
    if image is None or image.status != Image.Status.PULLING:
        logger.info("Pull of image %s skipped: not pulling any more", image_pk)
        return None
    operation = activity.pull_operation(image.pk)
    if image.registry is None:
        _fail(image, "The registry was deleted before the pull started.")
        return image
    target = PullTarget.from_image(image)
    store = Path(settings.IMAGE_STORE)
    sweep_partial_pulls()
    work = store / PULLS_DIR / f"{image.pk}-{secrets.token_hex(4)}"
    (work / "blobs").mkdir(parents=True)
    tmp = work / "image.tar"
    progress = _Progress(image, work, on_progress)
    logger.info("Pull of %s from %s started", target.source, target.registry.url)
    activity.start(
        operation,
        f"pull of {target.source} from {target.registry.name} ({target.registry.url}) "
        f"for linux/{settings.IMAGE_ARCH}",
    )
    try:
        with auth_file(target) as authfile:
            _skopeo(_copy_args(target, work, authfile), COPY_TIMEOUT, target, progress.read)
            image_id = read_image_id(tmp)
            activity.log(operation, f"archive downloaded: {image_id}, {tmp.stat().st_size} bytes")
            digest = _skopeo(_inspect_args(target, authfile), INSPECT_TIMEOUT, target).strip()
            activity.log(operation, f"manifest digest {digest}")
        return _finish(image.pk, tmp, image_id, digest, operation)
    except PullError as exc:
        logger.warning("Pull of %s failed: %s", target.source, exc)
        _fail(image, str(exc))
    except Exception:
        logger.exception("Pull of %s failed", target.source)
        _fail(image, "Unexpected error during the pull, see the server log.")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return image


def sweep_lost_pulls(now=None) -> list[int]:
    """Fail the pulls still ``pulling`` past ``STALE_AFTER``: their worker died (Celery beat).

    Until then the library shows them pulling, refuses to delete them and refuses a new pull of
    the reference. A healthy pull ends within its skopeo timeouts, below the bound; a task
    that runs later finds the image failed and does nothing (``run_pull``). Return the ids.
    """
    stale_before = (now or timezone.now()) - STALE_AFTER
    failed = []
    for pk in Image.objects.filter(
        status=Image.Status.PULLING, created_at__lt=stale_before
    ).values_list("pk", flat=True):
        with transaction.atomic():
            image = (
                Image.objects.select_for_update()
                .filter(pk=pk, status=Image.Status.PULLING, created_at__lt=stale_before)
                .first()
            )
            if image is None:
                continue
            _fail(image, "The pull stopped without an answer (worker restarted).")
        logger.warning("Pull of %s (image %s) failed: its worker was lost", image.reference, pk)
        failed.append(pk)
    return failed


def sweep_partial_pulls() -> int:
    """Remove the work directories of pulls that stopped without cleaning up; return how many.

    A worker killed during ``skopeo copy`` leaves its partial archive in ``PULLS_DIR``. An
    entry is removed when untouched for ``SWEEP_AFTER`` and no ``pulling`` row younger than
    ``STALE_AFTER`` owns it (entries are named ``<image pk>-<random>``).
    """
    pulls = Path(settings.IMAGE_STORE) / PULLS_DIR
    if not pulls.is_dir():
        return 0
    now = timezone.now()
    running = {
        str(pk)
        for pk in Image.objects.filter(
            status=Image.Status.PULLING, created_at__gt=now - STALE_AFTER
        ).values_list("pk", flat=True)
    }
    oldest = (now - SWEEP_AFTER).timestamp()
    removed = 0
    for entry in pulls.iterdir():
        try:
            if entry.stat().st_mtime > oldest or entry.name.split("-", 1)[0] in running:
                continue
        except OSError:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
        removed += 1
    if removed:
        logger.info("Removed %s partial pull(s) from %s", removed, pulls)
    return removed


class _Progress:
    """Bytes a running pull has written in its work directory (layers, then the archive).

    The figure only grows: while a layer moves from ``blobs`` into the archive both hold it
    for a moment.
    """

    def __init__(self, image: Image, work: Path, on_progress: ProgressCallback | None) -> None:
        """Remember the work directory and the size of the copy already in the library."""
        self.image_pk = image.pk
        self.work = work
        self.on_progress = on_progress
        self.done = 0
        self.expected = (
            Image.objects.live()
            .filter(reference=image.reference, status=Image.Status.READY)
            .exclude(pk=image.pk)
            .values_list("size_bytes", flat=True)
            .first()
            or 0
        )

    def written(self) -> int:
        """Bytes in the work directory now."""
        total = 0
        for path in self.work.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:  # a temporary layer file removed meanwhile
                continue
        return total

    def read(self) -> None:
        """Record the progress when it grew: the ``pulling`` row and ``on_progress``."""
        written = self.written()
        if written <= self.done:
            return
        self.done = written
        Image.objects.filter(pk=self.image_pk, status=Image.Status.PULLING).update(
            size_bytes=written
        )
        if self.on_progress is not None:
            self.on_progress(written, self.expected)


def _finish(image_pk: int, tmp: Path, image_id: str, digest: str, operation=None) -> Image | None:
    """Store the archive and make the image live (superseding the previous copy)."""
    now = timezone.now()
    with transaction.atomic():
        image = Image.objects.select_for_update().filter(pk=image_pk).first()
        if image is None or image.status != Image.Status.PULLING:
            if operation is not None:
                operation.append_log(["the image was removed or failed meanwhile: skipped"])
                operation.finish(operation.Status.CANCELLED, "Pull skipped: the image changed")
            return None
        live = (
            Image.objects.select_for_update()
            .live()
            .filter(reference=image.reference, status=Image.Status.READY)
            .exclude(pk=image.pk)
            .first()
        )
        if live and live.image_id == image_id:
            # Same image as the copy in the library: keep it, drop the new row.
            live.manifest_digest = live.remote_digest = digest
            live.update_available = False
            live.checked_at = now
            live.save(
                update_fields=[
                    "manifest_digest",
                    "remote_digest",
                    "update_available",
                    "checked_at",
                    "updated_at",
                ]
            )
            activity.succeed(
                operation,
                f"{live.reference}: the registry gave the image already in the library",
                image=live,
                same_image=True,
            )
            image.delete()
            logger.info("Pull of %s gave the image already in the library", live.reference)
            return live
        # Named per row: another row with the same image id keeps its own archive.
        name = archive_name(image)
        size = tmp.stat().st_size
        os.replace(tmp, Path(settings.IMAGE_STORE) / name)
        image.image_id = image_id
        image.manifest_digest = image.remote_digest = digest
        image.size_bytes = size
        image.archive_path = name
        image.status_message = ""
        image.update_available = False
        image.checked_at = now
        if live:
            image.save()
            live.supersede(image)
        else:
            image.status = Image.Status.READY
            image.save()
        transaction.on_commit(lambda: match_new_image(image))
        activity.succeed(
            operation,
            f"{image.reference} pulled: {image.short_id}, {filesizeformat(size)}"
            + (", replaces the previous copy" if live else ""),
        )
    logger.info("Pull of %s done: %s, %s bytes", image.reference, image_id, size)
    return image


def _fail(image: Image, message: str) -> None:
    """Mark ``image`` failed with ``message``, and its pull operation with it."""
    image.status = Image.Status.FAILED
    image.status_message = message[:255]
    image.size_bytes = 0  # the progress of the pull, not the size of an image
    image.save(update_fields=["status", "status_message", "size_bytes", "updated_at"])
    activity.fail(activity.pull_operation(image.pk), f"Pull of {image.reference}: {message}")


@contextmanager
def auth_file(target: PullTarget) -> Iterator[Path | None]:
    """Yield a 0600 skopeo auth file for the registry of ``target`` (None when anonymous).

    The file lives in a private temporary directory removed on exit, whatever happens.
    """
    credentials = client.credentials_of(target.registry)
    if credentials is None:
        yield None
        return
    user, secret = credentials
    token = base64.b64encode(f"{user}:{secret}".encode()).decode()
    with tempfile.TemporaryDirectory(prefix="netstudio-auth-") as directory:
        path = Path(directory) / "auth.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump({"auths": {target.host: {"auth": token}}}, handle)
        yield path


def _platform_args() -> list[str]:
    """Platform flags: skopeo otherwise picks its own OS and fails on macOS."""
    return ["--override-os", "linux", "--override-arch", settings.IMAGE_ARCH]


def _copy_args(target: PullTarget, work: Path, authfile: Path | None) -> list[str]:
    """Arguments of ``skopeo copy`` to ``work/image.tar``, a docker-archive tagged with the
    image reference. The layers are fetched into ``work/blobs`` (skopeo's default is /var/tmp):
    on the store's disk, and counted in the progress."""
    auth = ["--src-authfile", str(authfile)] if authfile else ["--src-no-creds"]
    tmp = work / "image.tar"
    return [
        "copy",
        *_platform_args(),
        "--tmpdir",
        str(work / "blobs"),
        *auth,
        f"docker://{target.source}",
        f"docker-archive:{tmp}:{target.reference}",
    ]


def _inspect_args(target: PullTarget, authfile: Path | None) -> list[str]:
    """Arguments of ``skopeo inspect`` printing the top-level manifest digest."""
    auth = ["--authfile", str(authfile)] if authfile else ["--no-creds"]
    return [
        "inspect",
        *_platform_args(),
        *auth,
        "--format",
        "{{.Digest}}",
        f"docker://{target.source}",
    ]


def _skopeo(
    args: list[str], timeout: int, target: PullTarget, watch: Callable[[], None] | None = None
) -> str:
    """Run skopeo with ``args``; return its output or raise ``PullError``.

    ``watch`` is called every ``PROGRESS_INTERVAL`` seconds while skopeo runs, and at the end.
    """
    try:
        process = subprocess.Popen(
            [settings.SKOPEO_BIN, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
        )
    except FileNotFoundError as exc:
        raise PullError("skopeo is not installed on the NetStudio server (SKOPEO_BIN).") from exc
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        try:
            stdout, stderr = process.communicate(timeout=max(0.0, min(PROGRESS_INTERVAL, left)))
            break
        except subprocess.TimeoutExpired as exc:
            if time.monotonic() >= deadline:
                process.kill()
                process.communicate()
                raise PullError(f"The pull did not finish within {timeout // 60} minutes.") from exc
            if watch is not None:
                watch()
    if watch is not None:
        watch()
    if process.returncode != 0:
        raise PullError(explain(stderr, target))
    return stdout


def explain(stderr: str, target: PullTarget) -> str:
    """Turn the skopeo error output into a message for the library."""
    lines = [line for line in stderr.strip().splitlines() if line.strip()]
    text = lines[-1] if lines else "no error output"
    match = _SKOPEO_MSG.search(text)
    if match:
        text = match.group(1).replace('\\"', '"')
    low = text.lower()
    name = target.registry.name
    with_credentials = client.credentials_of(target.registry) is not None
    if "unauthorized" in low or "authentication required" in low:
        return f"Login refused by {name}." if with_credentials else f"{name} requires credentials."
    if "toomanyrequests" in low or "too many requests" in low:
        return f"{name} is limiting requests (HTTP 429), try again later."
    if "manifest unknown" in low:
        return f"Tag {target.tag} not found in {target.path} on {name}."
    if "denied" in low or "name unknown" in low or "not found" in low:
        return (
            f"{name} refused {target.path}: the repository does not exist "
            "or the credentials cannot read it."
        )
    if "no image found in image index" in low:
        return f"{target.path}:{target.tag} has no linux/{settings.IMAGE_ARCH} image."
    if any(word in low for word in ("no such host", "connection refused", "i/o timeout")):
        return f"Cannot connect to {name}."
    return f"skopeo failed: {text}"[:255]


def read_image_id(archive: Path) -> str:
    """Return ``sha256:<config digest>`` from the ``manifest.json`` of a docker-archive."""
    try:
        with tarfile.open(archive) as tar:
            member = tar.extractfile("manifest.json")
            manifest = json.load(member) if member else None
    except (tarfile.TarError, KeyError, ValueError, OSError) as exc:
        raise PullError("The pulled archive has no readable manifest.json.") from exc
    if not isinstance(manifest, list) or not manifest or not isinstance(manifest[0], dict):
        raise PullError("The pulled archive has no image in its manifest.json.")
    match = _CONFIG_DIGEST.search(str(manifest[0].get("Config", "")))
    if not match:
        raise PullError("The pulled archive does not name its image config.")
    return f"sha256:{match.group(1)}"
