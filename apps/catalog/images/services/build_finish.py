"""Optional last steps of a build: registry push and template update.

- ``push_to_registry``: ``skopeo copy docker-archive:<library archive> docker://<registry>/<ref>``
  on the NetStudio side (no Docker daemon), with the registry credentials in a 0600
  auth file removed afterwards (as for a pull); an anonymous registry gets
  ``--dest-no-creds``. Hosts never talk to registries.
- ``update_template``: the first template of the build kind gets the image as its default; the
  image it had stays allowed. Without a template of the kind, one is created from the recipe
  defaults when NetStudio offers the kind.
"""

import base64
import json
import logging
import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.catalog.images.services import registry as client
from apps.catalog.images.services.archive import archive_file
from apps.catalog.images.services.recipes import recipe_for
from apps.catalog.models import ImageBuild, Registry
from apps.core import events

logger = logging.getLogger(__name__)

#: Seconds a push of a large archive may take.
PUSH_TIMEOUT = 3600


class PushError(Exception):
    """The push failed; the message is safe to show (no credential)."""


@contextmanager
def dest_auth_file(registry: Registry) -> Iterator[Path | None]:
    """Yield a 0600 skopeo auth file for ``registry`` (None when anonymous), removed on exit."""
    credentials = client.credentials_of(registry)
    if credentials is None:
        yield None
        return
    user, secret = credentials
    token = base64.b64encode(f"{user}:{secret}".encode()).decode()
    with tempfile.TemporaryDirectory(prefix="netstudio-auth-") as directory:
        path = Path(directory) / "auth.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump({"auths": {registry.url: {"auth": token}}}, handle)
        yield path


def push_args(archive: Path, destination: str, authfile: Path | None) -> list[str]:
    """Arguments of the skopeo copy of a library archive to ``destination``."""
    auth = ["--dest-authfile", str(authfile)] if authfile else ["--dest-no-creds"]
    return ["copy", *auth, f"docker-archive:{archive}", f"docker://{destination}"]


def push_to_registry(build: ImageBuild) -> None:
    """Copy the built image to its registry; raise ``PushError`` with the reason."""
    archive = archive_file(build.image) if build.image else None
    if archive is None:
        raise PushError("the image has no archive in the library")
    registry = build.push_registry
    destination = build.pushed_to
    with dest_auth_file(registry) as authfile:
        try:
            result = subprocess.run(
                [settings.SKOPEO_BIN, *push_args(archive, destination, authfile)],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=PUSH_TIMEOUT,
                check=False,
            )
        except FileNotFoundError as exc:
            raise PushError("skopeo is not installed on the NetStudio server") from exc
        except subprocess.TimeoutExpired as exc:
            raise PushError(f"no end after {PUSH_TIMEOUT // 60} minutes") from exc
    if result.returncode != 0:
        lines = [line for line in result.stderr.strip().splitlines() if line.strip()]
        reason = lines[-1] if lines else f"skopeo exited with {result.returncode}"
        if "unauthorized" in reason.lower() or "denied" in reason.lower():
            reason = f"credentials refused by {registry.url} (push access needed)"
        raise PushError(reason[:300])
    logger.info("Build %s pushed to %s", build.pk, destination)


def update_template(build: ImageBuild) -> str:
    """Make the built image the default of the chosen template, or of a new template of its
    kind when none was chosen and no template has it; return the log line.

    A template is never created twice: the name is unique, so a second build of the same kind
    that ends at the same moment updates the template the first one created.
    """
    from apps.catalog.models import Template, TemplateImage

    reference = build.image.reference
    if not build.kind:
        return "template not updated: the recipe has no known containerlab kind"
    with transaction.atomic():
        template = None
        if build.template_id:
            template = Template.objects.select_for_update().filter(pk=build.template_id).first()
            if template is None:
                return "template not updated: the chosen template was deleted"
        if template is None:
            template = (
                Template.objects.select_for_update()
                .filter(kind=build.kind)
                .order_by("name")
                .first()
            )
        if template is None:
            if build.kind not in Template.Kind.values:
                return f"template not created: NetStudio does not offer the kind {build.kind} yet"
            template, created = _create_template(build, reference)
            build.template = template
            build.save(update_fields=["template", "updated_at"])
            if created:
                return f"template {template.name} created with {reference}"
        previous = template.default_image
        build.template = template
        build.save(update_fields=["template", "updated_at"])
        if previous == reference:
            return f"template {template.name} already uses {reference}"
        if previous:
            TemplateImage.objects.get_or_create(template=template, reference=previous)
        TemplateImage.objects.filter(template=template, reference=reference).delete()
        template.default_image = reference
        template.updated_by = build.created_by
        template.save(update_fields=["default_image", "updated_by", "updated_at"])
        events.record(
            "template.changed",
            f"Template {template.name}",
            user=build.created_by,
            changes=[("Default image", previous, reference)],
        )
        return f"template {template.name}: default image {reference} (was {previous})"


def _create_template(build: ImageBuild, reference: str):
    """Create the template of the build kind from the recipe defaults; ``(template, created)``.

    When another build created it meanwhile (same name), that one is returned to update.
    """
    from apps.catalog.models import Template

    recipe = recipe_for(build.recipe)
    category = recipe.category
    template = Template(
        name=recipe.label,
        category=category,
        vendor=recipe.vendor or "Other",
        netmap_type=(
            Template.NetmapType.FIREWALL
            if category == Template.Category.FIREWALL
            else Template.NetmapType.ROUTER
        ),
        kind=build.kind,
        default_image=reference,
        if_pattern="eth{n}",
        if_start=1,
        if_max=8,
        cpu=2,
        memory_mb=4096,
        updated_by=build.created_by,
    )
    template.full_clean(exclude=["slug", "name"])
    try:
        with transaction.atomic():
            template.save()
            events.record("template.created", f"Template {template.name}", user=build.created_by)
    except IntegrityError:
        existing = Template.objects.select_for_update().filter(name=recipe.label).first()
        if existing is None:
            raise
        if existing.kind != build.kind:
            raise ValueError(
                f"a template named {recipe.label} exists with the kind {existing.kind}"
            ) from None
        return existing, False
    return template, True
