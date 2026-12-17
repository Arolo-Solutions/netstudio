"""Update check and "Pull again" of registry images.

The check compares the digest of the tag in the registry with ``Image.manifest_digest``, the
top-level digest recorded by the pull. The registry digest comes from a ``HEAD`` on
``/v2/<repository>/manifests/<tag>`` (``Docker-Content-Digest``), which downloads no layer and
does not count as a pull on Docker Hub. The ``Accept`` header names the index and list types,
so that a multi-arch tag answers with the digest of its index, the same value skopeo reports.
A registry that answers without the header gets a ``GET`` whose body is hashed.

It runs:

- every day for the whole library (``check_image_updates_all``, Celery beat);
- on demand for one image (the "Check for updates" button of the library);
- before a lab start (``check_images``, used by the lab start dialog).

"Pull again" (``start_repull``) is a normal pull of the same reference: once it is done, the new
copy supersedes the live one (``Image.supersede``), and labs use it from their next start.
"""

import hashlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass

import httpx
from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.catalog.images.services import registry as client
from apps.catalog.images.services.pull import start_pull
from apps.catalog.images.services.reference import InvalidReference, PullTarget
from apps.catalog.models import Image

logger = logging.getLogger(__name__)

#: Manifest types accepted on the ``HEAD``: index and list first, so a multi-arch tag gives
#: the digest of its index (what ``skopeo inspect --format '{{.Digest}}'`` records).
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class CheckError(Exception):
    """The registry did not give the digest of the tag; the message is for the library."""


class RepullError(Exception):
    """An image that cannot be pulled again (upload, registry deleted, not live)."""


@dataclass(frozen=True)
class CheckResult:
    """Outcome of the check of one image."""

    image: Image
    ok: bool
    update_available: bool = False
    message: str = ""


@dataclass(frozen=True)
class Usage:
    """Templates and labs that name a reference, and how many of those labs are deployed."""

    templates: int = 0
    labs: int = 0
    deployed_labs: int = 0

    @property
    def total(self) -> int:
        """Templates plus labs."""
        return self.templates + self.labs


def checkable_images() -> QuerySet[Image]:
    """Live ready images pulled from a registry that still exists."""
    return (
        Image.objects.live()
        .filter(source=Image.Source.REGISTRY, status=Image.Status.READY, registry__isnull=False)
        .select_related("registry")
        .order_by("reference")
    )


def is_checkable(image: Image) -> bool:
    """True when ``image`` can be checked for updates and pulled again."""
    return (
        image.is_live
        and image.source == Image.Source.REGISTRY
        and image.status == Image.Status.READY
        and image.registry_id is not None
    )


def fetch_remote_digest(target: PullTarget) -> str:
    """Return the top-level digest of ``target`` in its registry, or raise ``CheckError``."""
    registry = target.registry
    url = f"https://{registry.url}/v2/{target.path}/manifests/{target.tag}"
    credentials = client.credentials_of(registry)
    headers = {"Accept": MANIFEST_TYPES}
    try:
        with client.new_client() as http:
            response = client.authorized_request(http, "HEAD", url, credentials, headers=headers)
            status = response.status_code
            if (status == 200 and not response.headers.get("Docker-Content-Digest")) or (
                status not in (200, 401, 403, 404, 429)
            ):
                # No digest header, or an error a HEAD cannot explain (no body): the GET
                # gives the manifest to hash, or the registry's own error message.
                response = client.authorized_request(http, "GET", url, credentials, headers=headers)
                if response.status_code == 200:
                    digest = response.headers.get("Docker-Content-Digest", "").strip()
                    return digest or "sha256:" + hashlib.sha256(response.content).hexdigest()
    except httpx.TimeoutException as exc:
        raise CheckError(f"No answer from {registry.name} within {client.TIMEOUT:g} s.") from exc
    except httpx.ConnectError as exc:
        raise CheckError(f"Cannot connect to {registry.name}.") from exc
    except client.InsecureRealmError as exc:
        raise CheckError(str(exc)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Update check on %s failed: %s", registry.url, type(exc).__name__)
        raise CheckError(f"Unexpected answer from {registry.name}.") from exc
    if response.status_code != 200:
        raise CheckError(_status_message(target, response.status_code, registry_error(response)))
    digest = response.headers["Docker-Content-Digest"].strip()
    if not digest.startswith("sha256:"):
        raise CheckError(f"Unexpected digest from {registry.name}.")
    return digest


def registry_error(response: httpx.Response) -> str:
    """Return the message of a registry error body (``{"errors": [{"message"}]}``), or ""."""
    try:
        errors = response.json().get("errors") or []
        message = str(errors[0].get("message") or errors[0].get("code") or "")
    except ValueError, AttributeError, IndexError, TypeError:
        return ""
    return message.strip()[:160]


def _status_message(target: PullTarget, status: int, detail: str = "") -> str:
    """Explain a registry answer other than 200 to the manifest request, with what to do."""
    name = target.registry.name
    said = f" ({detail})" if detail else ""
    if status in (401, 403):
        if client.credentials_of(target.registry) is None:
            return f"{name} requires credentials for {target.path}: add them to the registry."
        return f"Login refused by {name}: check the credentials of the registry."
    if status == 404:
        return f"Tag {target.tag} not found in {target.path} on {name}."
    if status == 429:
        return f"{name} is limiting requests (HTTP 429), try again later."
    if status == 400:
        return (
            f"{name} refused the repository name {target.path}{said}. "
            f"Check that the image exists under this name in {name}."
        )
    if status >= 500:
        return f"{name} has a server error (HTTP {status}){said}, try again later."
    return f"{name} answered HTTP {status}{said}. Test the registry connection, then try again."


def check_image(image: Image) -> CheckResult:
    """Check one image and record ``remote_digest``, ``update_available`` and ``checked_at``.

    A failed check records nothing: the last known state stays, and the message says why.
    """
    if not is_checkable(image):
        return CheckResult(
            image,
            False,
            message="Only live images pulled from a declared registry can be checked for updates.",
        )
    try:
        digest = fetch_remote_digest(PullTarget.from_image(image))
    except (CheckError, InvalidReference) as exc:
        logger.info("Update check of %s failed: %s", image.reference, exc)
        return CheckResult(image, False, image.update_available, str(exc))
    # A pull without a recorded digest cannot be compared: it is not called an update.
    available = bool(image.manifest_digest) and digest != image.manifest_digest
    now = timezone.now()
    # update(): the row may change meanwhile (a pull finishing); only these fields are written.
    Image.objects.filter(pk=image.pk).update(
        remote_digest=digest, update_available=available, checked_at=now, updated_at=now
    )
    image.remote_digest, image.update_available, image.checked_at = digest, available, now
    logger.info(
        "Update check of %s: %s", image.reference, "update available" if available else "up to date"
    )
    return CheckResult(image, True, available)


def check_images(images: Iterable[Image]) -> list[CheckResult]:
    """Check several images (the images of a lab before its start)."""
    return [check_image(image) for image in images if is_checkable(image)]


def check_image_updates_all() -> dict[str, int]:
    """Check every checkable image of the library; return the counts of the run."""
    counts = {"checked": 0, "updates": 0, "failed": 0}
    for result in check_images(checkable_images()):
        if not result.ok:
            counts["failed"] += 1
            continue
        counts["checked"] += 1
        counts["updates"] += int(result.update_available)
    return counts


def start_repull(image: Image, user, *, queue: bool = True) -> Image:
    """Queue a new pull of the reference of ``image`` ("Pull again").

    The new copy supersedes ``image`` once pulled, or is dropped when the registry still gives
    the same image. Raise ``RepullError`` when the image cannot be pulled again, and
    ``PullInProgress`` when a pull of the reference is already running. ``queue`` False leaves
    the pull to the caller (``run_pull``, see ``start_pull``).
    """
    if not is_checkable(image):
        raise RepullError("Only live images pulled from a declared registry can be pulled again.")
    try:
        target = PullTarget.from_image(image)
    except InvalidReference as exc:
        raise RepullError(str(exc)) from exc
    return start_pull(target, user, queue=queue)


def usage(reference: str) -> Usage:
    """Templates and labs that name ``reference`` (the "Used by" line of the dialog)."""
    from apps.catalog.models import Template
    from apps.labs.models import Lab

    templates = (
        Template.objects.filter(Q(default_image=reference) | Q(images__reference=reference))
        .distinct()
        .count()
    )
    labs = Lab.objects.filter(nodes__image_reference=reference).distinct()
    return Usage(
        templates=templates,
        labs=labs.count(),
        deployed_labs=labs.filter(state__in=Lab.DEPLOYED_STATES).count(),
    )
