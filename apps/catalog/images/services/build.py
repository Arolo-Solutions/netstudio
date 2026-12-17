"""Image builds from vrnetlab recipes.

A build is one ``image_build`` operation of the build host:

1. ``start_build`` (the dialog): checks, the ``ImageBuild`` row and the operation, which waits
   for its job (``more_jobs``). Celery ``prepare_build`` then exports the recipe repository at
   the commit (``git archive``, NetStudio side) to ``IMAGE_STORE/.builds/<pk>/`` and
   adds job ``image.build`` (``job_payload``).
2. The daemon fetches the recipe archive and the vendor file from NetStudio
   (``/daemon/v1/builds/<pk>/recipe`` and ``/vendor-file``), runs ``make``, ``docker save``, and
   sends the archive back in chunks (``/daemon/v1/builds/<pk>/archive``, an ``ImageUpload`` of
   purpose ``build_output``). The build host never talks to the Git server and never gets its
   credentials.
3. The last chunk queues the verification of the archive (``upload.run_verify``): the image
   goes to the library with source "Built" (``output_verified``). Once the job has also
   succeeded, Celery ``finish_build`` runs the optional registry push and template update,
   removes the files of the build and ends the operation.

A failure anywhere fails the build and its operation (``fail_build``, and the operation handler
of ``image_build`` when a job fails or expires), and removes its files.
"""

import fnmatch
import logging
import re
import shutil
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from django.conf import settings
from django.db import transaction
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone

from apps.catalog.images.services import upload as uploads
from apps.catalog.images.services.build_sources import export_recipes
from apps.catalog.images.services.recipes import (
    Recipe,
    check_disk_filename,
    check_safe_name,
    final_disk_name,
    is_zip,
    recipe_for,
)
from apps.catalog.images.services.reference import InvalidReference, split_reference
from apps.catalog.models import BuildSource, Image, ImageBuild, ImageUpload, Registry
from apps.core import events
from apps.gitsync.services.errors import GitError
from apps.hosts.models import Host
from apps.operations.models import Job, Operation
from apps.operations.services.prune import active_prune

logger = logging.getLogger(__name__)

#: Folder of the files of the builds, inside IMAGE_STORE.
BUILDS_DIR = ".builds"
#: Name of the recipe repository archive in the folder of a build.
RECIPE_ARCHIVE = "recipe.tar"
#: Steps of a build as the operation shows them (``steps``): NetStudio, the daemon, NetStudio.
DAEMON_STEPS = (
    ("recipe", "Fetch recipe"),
    ("vendor", "Transfer vendor file"),
    ("make", "make"),
    ("save", "docker save"),
    ("upload", "Send to NetStudio"),
    ("cleanup", "Clean up"),
)


class BuildRefused(Exception):
    """The build cannot start; the message says why."""


@dataclass(frozen=True)
class HostCheck:
    """One check of a build host: ``ok``, ``warn`` (unknown) or ``fail``."""

    label: str
    state: str
    text: str


def build_dir(build: ImageBuild) -> Path:
    """The folder of the files of ``build`` (recipe archive), under IMAGE_STORE."""
    return Path(settings.IMAGE_STORE) / BUILDS_DIR / str(build.pk)


def recipe_archive(build: ImageBuild) -> Path:
    """The recipe repository archive of ``build``."""
    return build_dir(build) / RECIPE_ARCHIVE


def vendor_path(build: ImageBuild) -> Path | None:
    """The vendor file of ``build`` in the store, None when it is gone."""
    upload = build.vendor_upload
    if upload is None or upload.status != ImageUpload.Status.DONE:
        return None
    path = uploads.temp_file(upload)
    return path if path.is_file() else None


def required_disk(size_bytes: int) -> int:
    """Free disk the build host needs for a vendor file of ``size_bytes`` (about 3 times)."""
    return size_bytes * settings.IMAGE_BUILD_DISK_FACTOR


def build_hosts():
    """Hosts that can be asked to build: with an active daemon, by name."""
    return (
        Host.objects.filter(
            daemon_credential__isnull=False, daemon_credential__revoked_at__isnull=True
        )
        .exclude(status=Host.Status.MAINTENANCE)
        .order_by("name")
    )


def host_checks(host: Host, size_bytes: int, recipe: Recipe) -> list[HostCheck]:
    """The checks of ``host`` as a build host: daemon, Docker, KVM, disk.

    From the last facts the daemon reported; the daemon checks again before it starts.
    """
    facts = host.host_facts
    checks = []
    online = host.status == Host.Status.ONLINE
    checks.append(
        HostCheck(
            "Daemon",
            "ok" if online else "warn",
            "online" if online else f"{host.get_status_display().lower()}: the build waits for it",
        )
    )
    if facts.docker_ok is False:
        checks.append(HostCheck("Docker", "fail", facts.docker_error or "not running"))
    elif facts.docker_ok:
        checks.append(HostCheck("Docker", "ok", facts.docker_version or "running"))
    else:
        checks.append(HostCheck("Docker", "warn", "not reported yet"))
    if facts.kvm is True:
        checks.append(HostCheck("/dev/kvm", "ok", "present"))
    elif recipe.kvm_at_build:
        state, text = ("fail", "missing") if facts.kvm is False else ("warn", "not reported")
        checks.append(HostCheck("/dev/kvm", state, f"{text}: this recipe boots the VM in make"))
    else:
        state = "missing" if facts.kvm is False else "not reported"
        checks.append(HostCheck("/dev/kvm", "ok", f"{state}, not needed to build this recipe"))
    need = required_disk(size_bytes)
    free = facts.disk_free_bytes
    if not size_bytes:
        checks.append(HostCheck("Free disk", "warn", "known once the vendor file is uploaded"))
    elif free is None:
        checks.append(
            HostCheck("Free disk", "warn", f"not reported, {filesizeformat(need)} needed")
        )
    else:
        state = "ok" if free >= need else "fail"
        checks.append(
            HostCheck(
                "Free disk",
                state,
                f"{filesizeformat(free)} free, {filesizeformat(need)} needed "
                f"({settings.IMAGE_BUILD_DISK_FACTOR} times the vendor file)",
            )
        )
    return checks


def vendor_files() -> list[ImageUpload]:
    """Vendor files ready for a build (verified, file still in the store), newest first."""
    rows = (
        ImageUpload.objects.filter(
            purpose=ImageUpload.Purpose.VENDOR_FILE, status=ImageUpload.Status.DONE
        )
        .select_related("uploaded_by")
        .order_by("-created_at")
    )
    return [row for row in rows if uploads.temp_file(row).is_file()]


def default_target(recipe: Recipe, version: str, repository: str = "") -> str:
    """The library reference proposed for a build: what the recipe's ``make`` produces.

    ``repository`` is what the recipe ``Makefile`` names (``MakefileHints.repository``); the
    folder name is the last guess.
    """
    if not version:
        return ""
    return recipe.built_reference(version) or (
        f"{repository or 'vrnetlab/' + recipe.path.split('/')[-1]}:{version}"
    )


_REPO_PART = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*\Z")
_HOST = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?\Z")
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")


def check_target(reference: str) -> str:
    """Return ``reference`` as the library and ``docker save`` spell it, else ``ValueError``.

    The repository is lowercased and Docker Hub spelled short (``docker.io/``, ``library/``
    dropped), so the reference the archive holds is the one the build expects; anything
    Docker would refuse is refused here, at form time, not after the transfer.
    """
    reference = reference.strip()
    try:
        host, name, tag = split_reference(reference)
    except InvalidReference as exc:
        raise ValueError(str(exc)) from exc
    if not name or not tag:
        raise ValueError("Enter the image name with its tag: repository:tag.")
    if host in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        host = ""
    name = name.lower()
    if not host and name.startswith("library/"):
        name = name.removeprefix("library/")
    if host and not _HOST.match(host):
        raise ValueError(f"{host} is not a registry host.")
    if not all(_REPO_PART.match(part) for part in name.split("/")):
        raise ValueError(
            "The repository holds lowercase letters, digits and '.', '_', '-' between them, "
            "parts separated by '/'."
        )
    if not _TAG.match(tag):
        raise ValueError("The tag holds letters, digits, '_', '.' and '-' (128 at most).")
    return f"{host}/{name}:{tag}" if host else f"{name}:{tag}"


def zip_disk_member(path: Path, pattern: str) -> tuple[str, int] | None:
    """The disk image a vendor zip holds, as the daemon picks it: the largest member whose
    base name matches ``pattern`` (any member when empty). ``(base name, uncompressed size)``,
    None when no member matches or the file is not a zip."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
    except zipfile.BadZipFile, OSError:
        return None
    best = None
    for member in members:
        base = PurePosixPath(member.filename).name
        if pattern and not fnmatch.fnmatch(base.lower(), pattern.lower()):
            continue
        if best is None or member.file_size > best[1]:
            best = (base, member.file_size)
    return best


def previous_commit(source: BuildSource) -> str:
    """The commit of the last build of ``source`` that succeeded ("" when none)."""
    build = (
        ImageBuild.objects.filter(source=source, status=ImageBuild.Status.SUCCEEDED)
        .exclude(commit="")
        .order_by("-created_at")
        .first()
    )
    return build.commit if build else ""


def start_build(
    *,
    source: BuildSource,
    recipe_path: str,
    vendor_upload: ImageUpload,
    version: str,
    disk_filename: str,
    target_reference: str,
    host: Host,
    user,
    keep_on_host: bool = False,
    keep_vendor_file: bool = False,
    push_registry: Registry | None = None,
    push_reference: str = "",
    update_template: bool = False,
    template=None,
) -> ImageBuild:
    """Create the build and its operation, and queue the export of the recipe.

    Raise ``BuildRefused`` when the source has no such recipe, the vendor file is not ready,
    or a check of the host fails.
    """
    from apps.catalog.images.tasks import prepare_build  # here: the tasks import this module
    from apps.operations.services.operations import create_operation

    if not source.commit or recipe_path not in (source.recipes or []):
        raise BuildRefused(f"{source.name} has no recipe {recipe_path}: scan it again.")
    if vendor_upload.purpose != ImageUpload.Purpose.VENDOR_FILE or (
        vendor_upload.status != ImageUpload.Status.DONE
    ):
        raise BuildRefused("The vendor file is not uploaded yet.")
    if not uploads.temp_file(vendor_upload).is_file():
        raise BuildRefused("The vendor file is no longer in NetStudio: upload it again.")
    recipe = recipe_for(recipe_path)
    failed = [c for c in host_checks(host, vendor_upload.size_bytes, recipe) if c.state == "fail"]
    if failed:
        raise BuildRefused(
            f"{host.name} cannot build it: "
            + "; ".join(f"{check.label} {check.text}" for check in failed)
            + "."
        )
    check_disk_filename(disk_filename)
    try:
        target_reference = check_target(target_reference)
        check_safe_name(vendor_upload.filename, "The vendor file name")
        disk_image = vendor_upload.filename
        if is_zip(vendor_upload.filename):
            member = zip_disk_member(uploads.temp_file(vendor_upload), recipe.disk_pattern)
            if member is None:
                raise BuildRefused(
                    f"The vendor zip holds no {recipe.disk_pattern or 'file'}: upload the disk "
                    "image or the vendor zip of this platform."
                )
            limit = settings.IMAGE_BUILD_MAX_VENDOR_GB * 1024**3
            if member[1] > limit:
                raise BuildRefused(
                    f"{member[0]} is {filesizeformat(member[1])} once extracted, over the "
                    f"{settings.IMAGE_BUILD_MAX_VENDOR_GB} GB limit."
                )
            disk_image = member[0]
        final_disk_name(disk_filename, disk_image)
    except ValueError as exc:
        raise BuildRefused(str(exc)) from exc
    if template is not None and template.kind != recipe.kind:
        raise BuildRefused(f"{template.name} is not a {recipe.kind} template.")
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host.pk).first()
        if ImageBuild.objects.filter(host=host, status__in=ImageBuild.ACTIVE_STATUSES).exists():
            raise BuildRefused(
                f"A build is already running on {host.name}: start this one once it ends."
            )
        if active_prune(host) is not None:
            raise BuildRefused(
                f"Free disk space runs on {host.name}: start the build once it ends."
            )
        build = ImageBuild.objects.create(
            source=source,
            source_url=source.url,
            commit=source.commit,
            recipe=recipe_path,
            kind=recipe.kind,
            version=version,
            target_reference=target_reference,
            vendor_upload=vendor_upload,
            vendor_filename=vendor_upload.filename,
            vendor_sha256=vendor_upload.sha256,
            vendor_size_bytes=vendor_upload.size_bytes,
            disk_filename=disk_filename,
            host=host,
            keep_on_host=keep_on_host,
            keep_vendor_file=keep_vendor_file,
            push_registry=push_registry,
            push_reference=push_reference if push_registry else "",
            update_template=update_template,
            template=template if update_template else None,
            created_by=user,
        )
        operation = create_operation(
            Operation.Kind.IMAGE_BUILD,
            host=host,
            user=user,
            options={
                "build": build.pk,
                "recipe": recipe_path,
                "reference": target_reference,
                Operation.MORE_JOBS_OPTION: True,
            },
        )
        operation.image_reference = target_reference
        operation.save(update_fields=["image_reference", "updated_at"])
        build.operation = operation
        build.save(update_fields=["operation", "updated_at"])
        transaction.on_commit(lambda: prepare_build.delay(build.pk))
    logger.info(
        "Build %s of %s (%s) on host %s queued by %s",
        build.pk,
        target_reference,
        recipe_path,
        host.pk,
        user,
    )
    return build


def _log(build: ImageBuild, *lines: str) -> None:
    """Append ``lines`` to the log of the operation of ``build``."""
    if build.operation_id:
        build.operation.append_log(list(lines))


def run_prepare(build_pk: int) -> ImageBuild | None:
    """Export the recipe repository at the commit and add job ``image.build`` (Celery)."""
    from apps.operations.services.operations import add_jobs

    build = ImageBuild.objects.select_related("source", "operation", "host").filter(pk=build_pk)
    build = build.first()
    if build is None or build.status != ImageBuild.Status.PREPARING:
        return None
    operation = build.operation
    if operation is not None:
        operation.mark_running()
    _log(
        build,
        f"Build of {build.target_reference} from {build.recipe} on "
        f"{build.host.name if build.host else 'a deleted host'}",
        f"recipe: {build.source_url} at {build.short_commit}",
    )
    try:
        if build.source is None:
            raise BuildRefused("The build source was deleted.")
        if vendor_path(build) is None:
            raise BuildRefused("The vendor file is no longer in NetStudio: upload it again.")
        size = export_recipes(build.source, build.commit, recipe_archive(build))
    except (GitError, BuildRefused, OSError) as exc:
        message = str(exc) if not isinstance(exc, OSError) else f"Cannot write the recipe: {exc}"
        fail_build(build.pk, f"Recipe not exported: {message}")
        return build
    _log(build, f"recipe exported at {build.short_commit}: {filesizeformat(size)}")
    with transaction.atomic():
        locked = ImageBuild.objects.select_for_update().get(pk=build.pk)
        if locked.status != ImageBuild.Status.PREPARING:
            return locked
        locked.status = ImageBuild.Status.BUILDING
        locked.save(update_fields=["status", "updated_at"])
        add_jobs(operation, [(Job.Type.IMAGE_BUILD, job_payload(locked))])
    _log(build, f"job image.build queued for {build.host.name if build.host else 'the host'}")
    return build


def _absolute(path: str) -> str:
    """Absolute URL of a daemon API path."""
    return f"{settings.NETSTUDIO_PUBLIC_URL.rstrip('/')}{path}"


def job_payload(build: ImageBuild) -> dict[str, Any]:
    """Payload of job ``image.build`` (``tests/contract/build.json``)."""
    recipe = recipe_for(build.recipe)
    return {
        "build_id": build.pk,
        "recipe": {
            "url": _absolute(reverse("daemonapi:build-recipe", args=[build.pk])),
            "commit": build.commit,
            "path": build.recipe,
            "size_bytes": recipe_archive(build).stat().st_size,
        },
        "vendor_file": {
            "url": _absolute(reverse("daemonapi:build-vendor-file", args=[build.pk])),
            "name": build.vendor_filename,
            "size_bytes": build.vendor_size_bytes,
            "sha256": build.vendor_sha256,
            "disk_pattern": recipe.disk_pattern,
            "disk_name": build.disk_filename,
            "max_disk_bytes": settings.IMAGE_BUILD_MAX_VENDOR_GB * 1024**3,
        },
        "make_target": recipe.make_target,
        "version": build.version,
        "built_reference": recipe.built_reference(build.version),
        "image_glob": recipe.image_glob(),
        "target_reference": build.target_reference,
        "kvm_required": recipe.kvm_at_build,
        "upload_url": _absolute(reverse("daemonapi:build-archive", args=[build.pk])),
        "timeout_seconds": settings.IMAGE_BUILD_TIMEOUT_MINUTES * 60,
        "min_free_bytes": required_disk(build.vendor_size_bytes),
        "keep_on_host": build.keep_on_host,
    }


# Daemon side (``apps.daemonapi.views.builds``).


def held_build(host: Host, build_pk: int) -> ImageBuild | None:
    """The build ``build_pk`` of ``host`` whose ``image.build`` job the daemon holds, or None."""
    build = ImageBuild.objects.filter(
        pk=build_pk,
        host=host,
        status__in=[ImageBuild.Status.BUILDING, ImageBuild.Status.FINISHING],
    ).first()
    if build is None or build.operation_id is None:
        return None
    held = build.operation.jobs.filter(type=Job.Type.IMAGE_BUILD, status__in=Job.HELD_STATUSES)
    return build if held.exists() else None


def start_output(build: ImageBuild, size_bytes: int) -> tuple[ImageUpload, bool]:
    """The upload of the built archive: the one receiving for that size, or a new one.

    Raise ``uploads.UploadError`` for a size outside the limits.
    """
    limit = settings.IMAGE_BUILD_MAX_ARCHIVE_GB * 1024**3
    if size_bytes <= 0 or size_bytes > limit:
        raise uploads.UploadError(f"The archive must hold 1 byte to {limit // 1024**3} GB.")
    with transaction.atomic():
        build = ImageBuild.objects.select_for_update().get(pk=build.pk)
        current = build.output_upload
        if current is not None and current.size_bytes == size_bytes:
            # The answer to the last chunk can be lost: the daemon asks again and learns that
            # the whole archive is in (verifying, done), rather than sending it again.
            if current.status in (ImageUpload.Status.VERIFYING, ImageUpload.Status.DONE):
                return current, False
            if (
                current.status == ImageUpload.Status.RECEIVING
                and uploads.temp_file(current).is_file()
            ):
                return current, False
        if build.status != ImageBuild.Status.BUILDING:
            raise uploads.UploadError("The archive of this build is already in NetStudio.")
        if current is not None and current.status == ImageUpload.Status.RECEIVING:
            uploads.temp_file(current).unlink(missing_ok=True)
            current.delete()
        name = f"build-{build.pk}.tar"
        upload = uploads.new_upload(
            name, size_bytes, build.created_by, ImageUpload.Purpose.BUILD_OUTPUT
        )
        build.output_upload = upload
        build.save(update_fields=["output_upload", "updated_at"])
    _log(build, f"archive upload started: {filesizeformat(size_bytes)}")
    return upload, True


# End of the build.


def output_verified(build: ImageBuild, image: Image, *, replaced: bool) -> None:
    """The archive of ``build`` is in the library as ``image`` (inside the verification)."""
    from apps.catalog.images.tasks import finish_build

    build = ImageBuild.objects.select_for_update().get(pk=build.pk)
    if not build.is_active:
        return
    build.image = image
    build.status = ImageBuild.Status.FINISHING
    build.save(update_fields=["image", "status", "updated_at"])
    _log(
        build,
        f"{image.reference} added to the library as Built: {image.short_id}, "
        f"{filesizeformat(image.size_bytes)}"
        + (", replaces the previous copy" if replaced else ""),
    )
    transaction.on_commit(lambda: finish_build.delay(build.pk))


def job_ended(job: Job) -> None:
    """Result handler of ``image.build``: log the result; finish once the archive is in."""
    from apps.catalog.images.tasks import finish_build

    build = ImageBuild.objects.select_for_update().filter(operation_id=job.operation_id).first()
    if build is None:
        return
    result = job.result if isinstance(job.result, dict) else {}
    if job.status == Job.Status.SUCCEEDED:
        reference = result.get("reference") or build.target_reference
        _log(
            build,
            f"build host: {reference} built and sent"
            + (", kept on the host" if result.get("kept_on_host") else ", removed from the host"),
        )
        if build.status == ImageBuild.Status.FINISHING:
            transaction.on_commit(lambda: finish_build.delay(build.pk))


def operation_ended(operation: Operation) -> None:
    """End handler of ``image_build``: a failed or cancelled operation fails its build."""
    if operation.status == Operation.Status.SUCCEEDED:
        return
    for build in ImageBuild.objects.filter(operation=operation):
        if build.is_active:
            _mark_failed(build, operation.summary or "The build failed.")


def _mark_failed(build: ImageBuild, message: str) -> None:
    """Set ``build`` failed and remove its files once the transaction commits."""
    build.status = ImageBuild.Status.FAILED
    build.status_message = message[:500]
    build.save(update_fields=["status", "status_message", "updated_at"])
    pk = build.pk
    transaction.on_commit(lambda: cleanup(pk))
    logger.info("Build %s failed: %s", pk, message)


def fail_build(build_pk: int, message: str, statuses=ImageBuild.ACTIVE_STATUSES) -> bool:
    """Fail the build (when in one of ``statuses``) and its operation with ``message``.

    Return True when the build was failed here.
    """
    with transaction.atomic():
        build = ImageBuild.objects.select_for_update().filter(pk=build_pk).first()
        if build is None or build.status not in statuses:
            return False
        _mark_failed(build, message)
        operation = build.operation
        if operation is not None and operation.is_active:
            operation.append_log([f"failed: {message}"])
            operation.finish(Operation.Status.FAILED, message)
    return True


def cancel_build(build: ImageBuild, user) -> None:
    """Cancel a build that is preparing or building (administrators).

    The operation ends ``cancelled``; a job the daemon holds is failed, so the daemon's next
    call about it gets a conflict and it stops the job (``make`` killed, folder removed).
    Raise ``BuildRefused`` once the archive is in the library.
    """
    with transaction.atomic():
        build = ImageBuild.objects.select_for_update().get(pk=build.pk)
        if build.status not in ImageBuild.CANCELLABLE_STATUSES:
            raise BuildRefused("This build can no longer be cancelled.")
        message = f"Cancelled by {user.get_full_name() or user.get_username()}."
        now = timezone.now()
        for job in Job.objects.select_for_update().filter(
            operation_id=build.operation_id, status__in=[Job.Status.QUEUED, *Job.HELD_STATUSES]
        ):
            job.status = Job.Status.FAILED
            job.error = message
            job.finished_at = now
            job.save(update_fields=["status", "error", "finished_at", "updated_at"])
        _mark_failed(build, message)
        events.record("image.build_cancelled", f"Build {build.pk}", user=user)
        operation = build.operation
        if operation is not None and operation.is_active:
            operation.append_log([message])
            operation.finish(Operation.Status.CANCELLED, message)
    logger.info("Build %s cancelled by %s", build.pk, user)


#: A build left in these statuses for longer than this is resolved by ``sweep_builds``.
STUCK_AFTER = {
    ImageBuild.Status.PREPARING: timedelta(minutes=15),
    ImageBuild.Status.FINISHING: timedelta(minutes=15),
    ImageBuild.Status.PUBLISHING: timedelta(seconds=3600 + 900),
}
#: A preparing build that did not get its job for this long fails.
PREPARE_GIVE_UP = timedelta(hours=1)


def sweep_builds(now=None) -> list[str]:
    """Resolve the builds a lost Celery task left behind (Celery beat, every 5 minutes).

    - preparing, no job: the export is queued again, the build fails after an hour;
    - finishing: the finish runs (it acts once job and archive are in); a job that failed or
      an archive refused fails the build; an archive still ``verifying`` is verified again;
    - building, operation ended: failed with the operation summary;
    - publishing for longer than a push may take: failed (the image stays in the library).

    Return one line per build acted on.
    """
    from apps.catalog.images.tasks import finish_build, prepare_build, verify_upload

    now = now or timezone.now()
    done = []
    for build in ImageBuild.objects.filter(status__in=ImageBuild.ACTIVE_STATUSES).select_related(
        "operation", "output_upload"
    ):
        age = now - build.updated_at
        operation = build.operation
        if build.status == ImageBuild.Status.BUILDING:
            if operation is None or not operation.is_active:
                summary = (operation.summary if operation else "") or "The operation ended."
                if fail_build(build.pk, summary, (ImageBuild.Status.BUILDING,)):
                    done.append(f"build {build.pk}: failed, its operation ended")
            continue
        if age < STUCK_AFTER[build.status]:
            continue
        if build.status == ImageBuild.Status.PREPARING:
            if now - build.created_at > PREPARE_GIVE_UP:
                fail_build(
                    build.pk,
                    "The recipe was not exported within an hour (NetStudio worker down?).",
                    (ImageBuild.Status.PREPARING,),
                )
                done.append(f"build {build.pk}: failed, never prepared")
            else:
                ImageBuild.objects.filter(pk=build.pk).update(updated_at=now)
                prepare_build.delay(build.pk)
                done.append(f"build {build.pk}: export queued again")
        elif build.status == ImageBuild.Status.FINISHING:
            jobs = (
                operation.jobs.filter(type=Job.Type.IMAGE_BUILD)
                if operation
                else Job.objects.none()
            )
            if jobs.filter(status__in=[Job.Status.FAILED, Job.Status.EXPIRED]).exists():
                fail_build(build.pk, "The build job failed.", (ImageBuild.Status.FINISHING,))
                done.append(f"build {build.pk}: failed, its job failed")
            else:
                ImageBuild.objects.filter(pk=build.pk).update(updated_at=now)
                finish_build.delay(build.pk)
                done.append(f"build {build.pk}: finish queued again")
        elif build.status == ImageBuild.Status.PUBLISHING:
            fail_build(
                build.pk,
                f"{build.target_reference} is in the library, but the push or the template "
                "update was interrupted (NetStudio restart): run them again by hand.",
                (ImageBuild.Status.PUBLISHING,),
            )
            done.append(f"build {build.pk}: failed, publishing interrupted")
    # An archive whose verification was lost (worker restart) is verified again.
    stale = now - timedelta(minutes=30)
    for upload in ImageUpload.objects.filter(
        purpose=ImageUpload.Purpose.BUILD_OUTPUT,
        status=ImageUpload.Status.VERIFYING,
        updated_at__lt=stale,
    ):
        ImageUpload.objects.filter(pk=upload.pk).update(updated_at=now)
        verify_upload.delay(upload.pk)
        done.append(f"archive {upload.pk}: verification queued again")
    for line in done:
        logger.info("sweep_builds: %s", line)
    return done


def run_finish(build_pk: int) -> ImageBuild | None:
    """Push, update the template, clean up and end the build once job and archive are in."""
    with transaction.atomic():
        build = ImageBuild.objects.select_for_update().filter(pk=build_pk).first()
        if build is None or build.status != ImageBuild.Status.FINISHING or build.image is None:
            return None
        job = (
            build.operation.jobs.filter(type=Job.Type.IMAGE_BUILD, status=Job.Status.SUCCEEDED)
            .order_by("-sequence")
            .first()
        )
        if job is None:
            return None  # the result handler of the job calls again
        # The claim: only the call that moves the build to publishing pushes and updates.
        build.status = ImageBuild.Status.PUBLISHING
        build.status_message = ""
        build.save(update_fields=["status", "status_message", "updated_at"])
    from apps.catalog.images.services.build_finish import push_to_registry, update_template

    built_id = str((job.result or {}).get("image_id") or "") if isinstance(job.result, dict) else ""
    if built_id and built_id != build.image.image_id:
        fail_build(
            build.pk,
            f"The archive NetStudio received holds {build.image.short_id}, the build host "
            f"built {built_id[:19]}: not pushed, template unchanged.",
            statuses=(ImageBuild.Status.PUBLISHING,),
        )
        return build
    problems = []
    if build.push_registry_id and build.push_reference:
        try:
            push_to_registry(build)
            build.pushed_at = timezone.now()
            build.save(update_fields=["pushed_at", "updated_at"])
            _log(build, f"pushed to {build.pushed_to}")
        except Exception as exc:  # the image is in the library: the push is reported
            logger.warning("Build %s: push failed: %s", build.pk, exc)
            problems.append(f"the push to {build.pushed_to} failed: {exc}")
            _log(build, f"push to {build.pushed_to} failed: {exc}")
    if build.update_template:
        try:
            _log(build, update_template(build))
        except Exception as exc:
            logger.exception("Build %s: template update failed", build.pk)
            problems.append(f"the template update failed: {exc}")
            _log(build, f"template update failed: {exc}")
    with transaction.atomic():
        build = ImageBuild.objects.select_for_update().get(pk=build.pk)
        operation = Operation.objects.select_for_update().get(pk=build.operation_id)
        image = build.image
        if operation.image_id != image.pk:
            operation.image = image
            operation.image_reference = image.reference
            operation.save(update_fields=["image", "image_reference", "updated_at"])
        options = dict(operation.options)
        options.pop(Operation.MORE_JOBS_OPTION, None)
        operation.options = options
        operation.save(update_fields=["options", "updated_at"])
        if problems:
            message = f"{image.reference} built and added to the library, but " + "; ".join(
                problems
            )
            build.status = ImageBuild.Status.FAILED
            build.status_message = message[:500]
            build.save(update_fields=["status", "status_message", "updated_at"])
            if operation.is_active:
                operation.append_log([f"failed: {message}"])
                operation.finish(Operation.Status.FAILED, message)
        else:
            summary = f"{image.reference} built from {build.recipe} at {build.short_commit}"
            build.status = ImageBuild.Status.SUCCEEDED
            build.status_message = ""
            build.save(update_fields=["status", "status_message", "updated_at"])
            if operation.is_active:
                operation.append_log([f"{summary}: succeeded"])
                operation.finish(Operation.Status.SUCCEEDED, summary)
        transaction.on_commit(lambda: cleanup(build.pk))
    if build.keep_on_host and build.host_id:
        from apps.daemonapi.services.host_images import set_present

        set_present(build.host, [build.image_id], True)
    logger.info("Build %s ended: %s", build.pk, build.status)
    return build


def cleanup(build_pk: int) -> None:
    """Remove the files of an ended build: the recipe archive, the vendor file unless kept,
    and an archive upload left unfinished."""
    build = ImageBuild.objects.select_related("vendor_upload", "output_upload").filter(pk=build_pk)
    build = build.first()
    if build is None or build.is_active:
        return
    shutil.rmtree(build_dir(build), ignore_errors=True)
    vendor = build.vendor_upload
    if vendor is not None and not build.keep_vendor_file:
        others = ImageBuild.objects.filter(vendor_upload=vendor).exclude(pk=build.pk)
        needed = (
            others.filter(status__in=ImageBuild.ACTIVE_STATUSES).exists()
            or others.filter(keep_vendor_file=True).exists()
        )
        if not needed:
            with transaction.atomic():
                uploads.delete_upload_file(vendor)
            logger.info("Build %s: vendor file %s removed", build.pk, build.vendor_filename)
    output = build.output_upload
    if output is not None and output.status == ImageUpload.Status.RECEIVING:
        uploads.temp_file(output).unlink(missing_ok=True)
        output.delete()


def steps(operation: Operation) -> list[tuple[str, str]]:
    """``(label, state)`` of each step of a build operation (``done``, ``current``,
    ``failed``, ``pending``): NetStudio prepares the recipe, the daemon's own steps (from the
    progress message of its job), then the library, push and template steps."""
    build = ImageBuild.objects.filter(operation=operation).first()
    if build is None:
        return []
    job = operation.jobs.filter(type=Job.Type.IMAGE_BUILD).order_by("-sequence").first()
    failed = operation.status in (Operation.Status.FAILED, Operation.Status.CANCELLED)
    labels = ["Export recipe", *(label for _key, label in DAEMON_STEPS), "Add to library"]
    if build.push_registry_id:
        labels.append("Push to registry")
    if build.update_template:
        labels.append("Update template")
    # Index of the step under way (len(labels) when every step is done).
    if build.status == ImageBuild.Status.SUCCEEDED:
        current = len(labels)
    elif job is None:
        current = 0
    elif job.status == Job.Status.SUCCEEDED:
        current = len(DAEMON_STEPS) + 1 + (1 if build.image_id else 0)
        if build.image_id and build.status not in (
            ImageBuild.Status.FINISHING,
            ImageBuild.Status.PUBLISHING,
        ):
            current = len(labels)
    else:
        message = str((job.progress or {}).get("message", ""))
        keys = [key for key, _label in DAEMON_STEPS]
        key = message.split(":", 1)[0].strip()
        current = 1 + (keys.index(key) if key in keys else 0)
    result = []
    for index, label in enumerate(labels):
        if index < current:
            state = "done"
        elif index == current:
            state = "failed" if failed else ("current" if operation.is_active else "pending")
        else:
            state = "pending"
        result.append((label, state))
    return result
