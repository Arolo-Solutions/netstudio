"""Image updates at lab start, before its jobs.

Before a start, the registry images of the lab (live ready copies pulled from a declared
registry, never uploads) are checked for a newer version of their tag:

- ``start_updates(lab)`` runs the check for the start dialog: the images with a newer version,
  the nodes that use them, how many other labs use them, and the registries that could not be
  reached;
- ``apply_start_updates(operation)`` runs in the Celery task of the start, before its jobs are
  created: it checks again, pulls the new versions the user chose (or every one when the lab
  setting "Update images at start" is on) through the library, like "Pull again", and logs each
  outcome in the operation log. A registry that cannot be reached, or a pull that fails, is
  logged and the start goes on with the copy in the library: it is never a start failure.

The choice is stored in ``Operation.options["update_images"]``: ``"all"`` (the lab setting), or
the list of the references to pull (empty: pull nothing).
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

from django.db.models import F
from django.template.defaultfilters import filesizeformat
from django.utils import timezone

from apps.catalog.images.services.pull import ProgressCallback, PullInProgress, run_pull, start_pull
from apps.catalog.images.services.resolve import candidate_registries, lookup
from apps.catalog.images.services.update import (
    CheckResult,
    RepullError,
    check_images,
    checkable_images,
    start_repull,
)
from apps.catalog.models import Image
from apps.labs.models import Lab
from apps.operations.models import Operation

logger = logging.getLogger(__name__)

#: ``Operation.options["update_images"]`` value: pull every image with a newer version.
PULL_ALL = "all"
#: Prefix of the operation log lines of this step.
LOG_PREFIX = "updates: "
#: Without the size of the library copy, a progress line every this many bytes.
PROGRESS_STEP_BYTES = 256 * 1024**2


@dataclass(frozen=True)
class ImageUpdate:
    """An image of the lab whose tag has a newer version in its registry."""

    image: Image
    nodes: list[str] = field(default_factory=list)
    other_labs: int = 0

    @property
    def reference(self) -> str:
        """Reference of the image, the value of the dialog checkbox."""
        return self.image.reference


@dataclass(frozen=True)
class CheckFailure:
    """An image whose registry did not answer the check; the start uses the library copy."""

    image: Image
    message: str


@dataclass(frozen=True)
class StartUpdates:
    """What the start dialog says about image updates."""

    updates: list[ImageUpdate] = field(default_factory=list)
    failures: list[CheckFailure] = field(default_factory=list)

    @property
    def references(self) -> list[str]:
        """References of the images with a newer version."""
        return [update.reference for update in self.updates]


def lab_images(lab: Lab) -> list[Image]:
    """Return the registry images of ``lab`` that can be checked for updates."""
    references = set(lab.nodes.values_list("image_reference", flat=True))
    return list(checkable_images().filter(reference__in=references))


def _image_update(lab: Lab, image: Image) -> ImageUpdate:
    """Return the dialog row of ``image``: nodes of ``lab`` using it and other labs."""
    nodes = lab.nodes.filter(image_reference=image.reference).order_by("name")
    others = (
        Lab.objects.filter(nodes__image_reference=image.reference)
        .exclude(pk=lab.pk)
        .distinct()
        .count()
    )
    return ImageUpdate(
        image=image, nodes=list(nodes.values_list("name", flat=True)), other_labs=others
    )


def start_updates(lab: Lab) -> StartUpdates:
    """Check the registry images of ``lab`` now and return what the start dialog lists.

    A failed check keeps the last known state of the image (``update_available`` of the daily
    check) and is listed in ``failures``.
    """
    updates, failures = [], []
    for result in check_images(lab_images(lab)):
        if not result.ok:
            failures.append(CheckFailure(result.image, result.message))
        if result.update_available:
            updates.append(_image_update(lab, result.image))
    return StartUpdates(updates=updates, failures=failures)


def update_choice(lab: Lab, references: Iterable[str] | None) -> str | list[str]:
    """Return ``Operation.options["update_images"]`` for a start of ``lab``.

    ``references`` are the images the user ticked in the start dialog; None (no dialog, or the
    dialog skipped) follows the lab setting: every update when it is on, none when it is off.
    """
    if references is None:
        return PULL_ALL if lab.update_images_at_start else []
    return sorted(set(references))


def _wanted(choice, reference: str) -> bool:
    """True when the start should pull the new version of ``reference``."""
    return choice == PULL_ALL or (isinstance(choice, list) and reference in choice)


def pull_progress_logger(reference: str, log) -> ProgressCallback:
    """Return the ``on_progress`` of a pull that logs it like an image transfer:
    at 25, 50 and 75 % of the copy in the library, else every ``PROGRESS_STEP_BYTES``."""
    logged = {"step": 0}

    def on_progress(done: int, expected: int) -> None:
        if expected:
            step = min(3, done * 4 // expected)
            if step > logged["step"]:
                logged["step"] = step
                log(
                    f"{LOG_PREFIX}{reference}: {step * 25}% pulled "
                    f"({filesizeformat(done)} of about {filesizeformat(expected)})"
                )
            return
        step = done // PROGRESS_STEP_BYTES
        if step > logged["step"]:
            logged["step"] = step
            log(f"{LOG_PREFIX}{reference}: {filesizeformat(done)} pulled so far")

    return on_progress


def _pull(image: Image, user, log=None) -> str:
    """Pull the new version of ``image`` now, through the library; return the log line.

    ``log`` (a line to the operation log) follows the progress of the pull.
    """
    reference = image.reference
    try:
        queued = start_repull(image, user, queue=False)
    except (RepullError, PullInProgress) as exc:
        reason = "a pull of it is already running" if isinstance(exc, PullInProgress) else exc
        return f"{reference} not pulled ({reason}), kept the library copy"
    on_progress = pull_progress_logger(reference, log) if log is not None else None
    pulled = run_pull(queued.pk, on_progress=on_progress)
    if pulled is None or pulled.status != Image.Status.READY:
        reason = pulled.status_message if pulled is not None else "the pull did not run"
        return f"{reference} pull failed ({reason}), kept the library copy"
    if pulled.pk != queued.pk:
        return f"{reference}: the registry gave the image already in the library"
    return f"{reference} updated in the library ({pulled.short_manifest_digest})"


def _outcome(result: CheckResult, choice, user, log=None) -> str:
    """Return the log line of one checked image, after its pull when one is wanted."""
    image = result.image
    registry = image.registry.name if image.registry else "its registry"
    if not result.ok:
        return (
            f"cannot check {image.reference} on {registry} ({result.message}), "
            "using the library copy"
        )
    if not result.update_available:
        return f"{image.reference} is up to date"
    if not _wanted(choice, image.reference):
        return f"{image.reference} has a newer version on {registry}, kept the library copy"
    return _pull(image, user, log)


def apply_start_updates(operation: Operation) -> None:
    """Check the images of the lab of ``operation`` and pull the chosen updates.

    Each image gets one line in the operation log, written as soon as it is known; an
    unexpected error on one image is logged and the others go on.
    """
    lab = operation.lab
    choice = operation.options.get("update_images", [])
    images = lab_images(lab)
    if not images:
        return
    reason = "lab setting" if choice == PULL_ALL else "option chosen at start"
    operation.append_log([f"{LOG_PREFIX}checking {len(images)} registry image(s)"])
    for image in images:
        try:
            results = check_images([image])
            if not results:
                continue
            (result,) = results
            if result.ok and result.update_available and _wanted(choice, image.reference):
                operation.append_log(
                    [f"{LOG_PREFIX}{image.reference} has a newer version, pulling ({reason})"]
                )
            line = _outcome(
                result, choice, operation.user, lambda text: operation.append_log([text])
            )
        except Exception:
            logger.exception("Image update of %s at start failed", image.reference)
            line = f"{image.reference}: unexpected error, kept the library copy"
        operation.append_log([LOG_PREFIX + line])


def missing_images(lab: Lab) -> list[str]:
    """The references of the nodes of ``lab`` that the library does not hold and a declared
    registry may give (it names the host, or the name is bare): the start pulls them on its own,
    nobody clicks. No registry is asked here."""
    references = set(lab.nodes.values_list("image_reference", flat=True))
    held = set(
        Image.objects.live()
        .filter(status=Image.Status.READY, reference__in=references)
        .values_list("reference", flat=True)
    )
    return [ref for ref in sorted(references - held) if candidate_registries(ref)]


def pull_missing_images(operation: Operation) -> str:
    """Pull the images ``missing_images`` lists, one line in the operation log each; return why
    the start cannot go on (the first image that did not come), or ``""``.

    A bare name is looked for in the declared registries; the node then uses the reference the
    pulled image is stored under.
    """
    lab = operation.lab
    log = lambda text: operation.append_log([text])  # noqa: E731
    for wanted in missing_images(lab):
        target = lookup(wanted).target
        if target is None:
            names = ", ".join(registry.name for registry in candidate_registries(wanted))
            return (
                f"{wanted} is not in the library and was not found in {names}: pull it from"
                " the registry that has it on the Images page, or pick another image."
            )
        reference = target.reference
        log(f"{LOG_PREFIX}{wanted} is not in the library, pulling it from {target.registry.name}")
        try:
            image = start_pull(target, operation.user, queue=False)
        except PullInProgress:
            return f"{reference} is already being pulled: start the lab again once it is done."
        pulled = run_pull(image.pk, on_progress=pull_progress_logger(reference, log))
        if pulled is None or pulled.status != Image.Status.READY:
            reason = pulled.status_message if pulled is not None else "the pull did not run"
            return f"{reference} could not be pulled from {target.registry.name}: {reason}"
        if reference != wanted:
            lab.nodes.filter(image_reference=wanted).update(image_reference=reference)
            # A change of the stored topology: a studio opened before gets a conflict.
            Lab.objects.filter(pk=lab.pk).update(
                topology_version=F("topology_version") + 1, updated_at=timezone.now()
            )
        log(f"{LOG_PREFIX}{reference} pulled into the library")
    return ""
