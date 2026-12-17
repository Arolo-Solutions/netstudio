"""Images: the library as each role sees it, pulls, and the administration (administrators):
the registries of the library and their browsing, and the row actions of the Library (read one
image, delete, check for an update, pull again, vendor and OS).

The library list is the one image read open to lab users: the studio shows the ready images and
the pulls they wait for. A viewer creates nothing, so pulls are refused.

Each action calls one method of the service the Images page calls (``RegistryCrud``,
``ImageCrud``), so the checks and the refusals are the same. Secrets: the password or token
of a registry is write-only. It is taken by ``create`` and ``update`` and never returned: a
registry says only whether one is stored (``has_secret``).
"""

from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.actions.common import text_arg
from apps.api.services.errors import BadRequest, NotFound
from apps.catalog.images.services import activity
from apps.catalog.images.services.browse import BrowseResult
from apps.catalog.images.services.crud import PLATFORM_FIELDS, ImageCrud, ImageDetail
from apps.catalog.images.services.registry import CheckResult
from apps.catalog.images.services.registry_crud import REGISTRY_FIELDS, RegistryCrud, TagList
from apps.catalog.models import Image, Registry
from apps.core.args import refuse_unknown

# Registries.


def registry_row(registry: Registry) -> dict:
    """Return a registry as the Registries tab shows it. No secret: ``has_secret`` only."""
    return {
        "id": registry.pk,
        "name": registry.name,
        "url": registry.url,
        "auth": registry.auth,
        "username": registry.username or None,
        "has_secret": registry.has_secret,
        "is_default": registry.is_default,
        "is_docker_hub": registry.is_docker_hub,
        "live_images": getattr(registry, "live_images", None),
        "last_test": {
            "ok": registry.last_test_ok,
            "at": serialize.when(registry.last_test_at),
            "message": registry.last_test_message or None,
        },
    }


def _tested(registry: Registry, result: CheckResult) -> dict:
    """Return a registry with the result of the connection test just run."""
    return {**registry_row(registry), "test": {"ok": result.ok, "message": result.message}}


def list_registries(caller: Caller) -> dict:
    """Return the registries, default first (administrators)."""
    return {"results": [registry_row(r) for r in RegistryCrud(caller.user).list()]}


def get_registry(caller: Caller, registry_id) -> dict:
    """Return one registry (administrators)."""
    return registry_row(RegistryCrud(caller.user).get(registry_id))


def create_registry(caller: Caller, data: dict) -> dict:
    """Declare a registry, as the registry dialog (administrators): ``name``, ``url``,
    ``auth``, ``username``, ``secret`` (write-only). It is tested once saved; ``test`` says how
    it went."""
    caller.require_write()
    refuse_unknown(data, REGISTRY_FIELDS, "A registry")
    return _tested(*RegistryCrud(caller.user).create(data))


def update_registry(caller: Caller, registry_id, data: dict) -> dict:
    """Change a registry (administrators): a field left out keeps its value; the secret left
    out is kept unless the URL or the authentication type changes. Tested once saved."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(REGISTRY_FIELDS)}.")
    refuse_unknown(data, REGISTRY_FIELDS, "A registry")
    return _tested(*RegistryCrud(caller.user).update(registry_id, data))


def delete_registry(caller: Caller, registry_id) -> dict:
    """Delete a registry (administrators); its images stay in the library."""
    caller.require_write()
    return {"deleted": RegistryCrud(caller.user).delete(registry_id)}


def test_registry(caller: Caller, registry_id) -> dict:
    """Test the connection of a registry with its stored credentials and record the result
    (administrators)."""
    caller.require_write()
    return _tested(*RegistryCrud(caller.user).test(registry_id))


def _browse(result: BrowseResult) -> dict:
    """Return what a registry listed, or the message that says why it listed nothing."""
    return {"truncated": result.truncated, "message": result.message or None}


def registry_repositories(caller: Caller, registry_id, query: str) -> dict:
    """Return the repositories of a registry for ``q``, as the pull dialog lists them: images
    (50 at most) and the folders under the typed prefix (administrators)."""
    result = RegistryCrud(caller.user).repositories(registry_id, query)
    return {
        "results": [{"name": r.name, "description": r.description or None} for r in result.items],
        "folders": list(result.folders),
        **_browse(result),
    }


def registry_tags(caller: Caller, registry_id, repository: str) -> dict:
    """Return the tags of a repository of a registry, newest first (300 at most), the tag a
    pull takes by default and those already in the library (administrators)."""
    if not repository.strip():
        raise BadRequest("Give the repository.")
    listing: TagList = RegistryCrud(caller.user).tags(registry_id, repository)
    return {
        "registry": listing.registry.name if listing.registry else None,
        "repository": listing.path or None,
        "results": list(listing.result.items),
        "default": listing.default or None,
        "in_library": sorted(listing.pulled),
        **_browse(listing.result),
    }


# The library.


def image_detail(detail: ImageDetail) -> dict:
    """Return an image as a Library row shows it, with who uses it and where it is."""
    image = detail.image
    build = image.build
    return {
        **image_row(image, True),
        "image_id": image.image_id or None,
        "manifest_digest": image.manifest_digest or None,
        "platform": {
            "vendor": image.platform.vendor,
            "os_model": image.platform.os,
            "source": image.platform.source,
            "set_vendor": image.vendor or None,
            "set_os_model": image.os_model or None,
        },
        "checked_at": serialize.when(image.checked_at),
        "remote_digest": image.remote_digest or None,
        "present_on": image.present_on,
        "older_copy_on": image.older_on,
        "templates": [{"id": t.pk, "name": t.name} for t in detail.templates],
        "labs": [{"id": lab.pk, "name": lab.name, "state": lab.state} for lab in detail.labs],
        "hosts": [
            {
                "id": choice.host.pk,
                "name": choice.host.name,
                "present": choice.present,
                "sending": choice.sending,
                "refused": choice.refused or None,
            }
            for choice in detail.hosts
        ],
        "build": None
        if build is None
        else {
            "id": build.pk,
            "recipe": build.recipe,
            "commit": build.commit,
            "vendor_filename": build.vendor_filename,
            "vendor_sha256": build.vendor_sha256,
        },
        "delete_refused": detail.delete_refused or None,
    }


def get_image(caller: Caller, image_id) -> dict:
    """Return one image of the library in detail (administrators)."""
    return image_detail(ImageCrud(caller.user).get(image_id))


def set_image_platform(caller: Caller, image_id, data: dict) -> dict:
    """Set or clear the vendor and the OS / model of an image (administrators): a field left
    out keeps its value, an empty one shows the derived value again."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(PLATFORM_FIELDS)}.")
    refuse_unknown(data, PLATFORM_FIELDS, "An image")
    image = ImageCrud(caller.user).set_platform(image_id, data)
    return get_image(caller, image.pk)


def delete_image(caller: Caller, image_id) -> dict:
    """Delete an image and its older copies with their archives (administrators); 409
    ``refused`` with the reason of the Delete dialog."""
    caller.require_write()
    done = ImageCrud(caller.user).delete(image_id)
    return {
        "deleted": done.image.reference,
        "copies": len(done.copies),
        "freed_bytes": done.freed_bytes,
    }


def check_image(caller: Caller, image_id) -> dict:
    """Check an image for an update in its registry now and record the result
    (administrators)."""
    caller.require_write()
    result = ImageCrud(caller.user).check(image_id)
    return {
        "ok": result.ok,
        "update_available": result.update_available,
        "message": result.message or None,
        "image": image_row(result.image, True),
    }


def repull_image(caller: Caller, image_id) -> dict:
    """Pull an image again (administrators); returns the new image and its pull operation."""
    caller.require_write()
    image = ImageCrud(caller.user).repull(image_id)
    return {"image": image_row(image, True), "operation": pull_operation(image)}


def image_row(image: Image, full: bool) -> dict:
    """Return an image of the library; ``full`` (administrators) adds its source and state."""
    data = {
        "id": image.pk,
        "reference": image.reference,
        "size_bytes": image.size_bytes,
        "status": image.status,
        "status_message": image.status_message or None,
    }
    if full:
        data.update(
            {
                "repository": image.repository,
                "tag": image.tag,
                "source": image.source,
                "registry": image.registry.name if image.registry_id else None,
                "update_available": image.update_available,
                "created_at": serialize.when(image.created_at),
            }
        )
    return data


def list_images(caller: Caller) -> list[dict]:
    """Return the image library with the state of each image (``ready``, ``pulling``,
    ``failed`` with its message): every live image for administrators, the ready and pulling
    ones for lab users (the studio library, and the pulls they wait for)."""
    return [image_row(image, caller.is_admin) for image in ImageCrud(caller.user).list()]


def pull_image(caller: Caller, data: dict) -> dict:
    """Pull an image into the library (administrators), one of three ways:

    - ``repository`` and ``tag`` in one ``registry`` (id or name, default the default registry);
    - ``reference`` (``postgres:18-alpine``, ``ghcr.io/x/y:1``): the registry that names it, or
      else the first declared one that has it (what the studio button does);
    - ``repositories`` (paths in one ``registry``) with an optional ``tag``: a whole folder at
      once, each image at its ``latest`` or newest tag.

    Each pull is an operation: the answer gives it (``operation``, ``operations`` for a
    folder), to follow with ``GET /operations/<id>`` or ``wait_operation``.
    """
    caller.require_write()
    caller.require_admin()
    crud = ImageCrud(caller.user)
    if data.get("reference"):
        result = crud.pull_reference(text_arg(data, "reference"))
        return {
            "image": image_row(result.image, True),
            "registry": result.registry.name,
            "operation": pull_operation(result.image),
        }
    found = _registry_of(data)
    if data.get("repositories") is not None:
        repositories = data["repositories"]
        if not isinstance(repositories, list) or not all(isinstance(r, str) for r in repositories):
            raise BadRequest("repositories must be a list of repository paths.")
        outcome = crud.pull_folder(
            {"registry": str(found.pk), "repositories": repositories, "tag": text_arg(data, "tag")}
        )
        return {
            "started": [image_row(image, True) for image in outcome.started],
            "operations": [pull_operation(image) for image in outcome.started],
            "already_pulling": outcome.running,
            "refused": [{"repository": r, "reason": why} for r, why in outcome.failed],
        }
    image = crud.pull(
        {
            "registry": str(found.pk),
            "repository": text_arg(data, "repository"),
            "tag": text_arg(data, "tag"),
        }
    )
    return {"image": image_row(image, True), "operation": pull_operation(image)}


def pull_operation(image: Image) -> dict | None:
    """Return the pull operation of a ``pulling`` image (None once it ended)."""
    operation = activity.pull_operation(image.pk)
    return serialize.operation_row(operation) if operation is not None else None


def _registry_of(data: dict) -> Registry:
    """The registry ``registry`` (id or name) names, the default one when it is empty."""
    registry = data.get("registry")
    if registry in (None, ""):
        found = Registry.objects.default_first().first()
    elif isinstance(registry, int) or (isinstance(registry, str) and registry.isdigit()):
        found = Registry.objects.filter(pk=int(registry)).first()
    else:
        found = Registry.objects.filter(name=registry).first()
    if found is None:
        raise NotFound("No such registry.")
    return found
