"""The image library, once, for the Images page, the REST API and the MCP tools.

``ImageCrud(user)`` is for administrators, but ``list`` (a role that creates labs).
``pull`` checks ``registry`` (an id), ``repository`` and ``tag`` with the form of the dialog and
queues the pull: ``Invalid`` carries the bound form, ``Conflict`` ``busy`` says the image is
already being pulled. The row actions of the Library are here too: ``get`` (what a row shows,
with who uses the image and where it is), ``delete``, ``check`` for an update, ``repull`` and
``set_platform``, with the refusals of their dialogs.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from django.db.models import Q

from apps.catalog.images.forms.platform import ImagePlatformForm
from apps.catalog.images.forms.pull import PullForm
from apps.catalog.images.services import browse, delete, library, platform, push, update
from apps.catalog.images.services.pull import PullInProgress, start_pull
from apps.catalog.images.services.reference import (
    InvalidReference,
    PullTarget,
    find_registry,
    split_reference,
)
from apps.catalog.models import Image, Registry
from apps.core import events
from apps.core.args import form_strings, text_arg
from apps.core.errors import Conflict, Forbidden, Invalid, NotFound, invalid_form
from apps.labs.services.access import is_administrator, require_creator

#: Images of a folder pulled at once, at most (the dialog lists as many).
MAX_FOLDER_IMAGES = browse.MAX_REPOSITORIES


@dataclass
class FolderPull:
    """What a pull of several images did: the images started, the references already being
    pulled, and why each of the others was refused."""

    started: list[Image] = field(default_factory=list)
    running: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


#: The fields of the vendor and OS dialog of an image.
PLATFORM_FIELDS = ("vendor", "os_model")


@dataclass
class ImageDetail:
    """What the Library shows of one image (``platform``, ``used_by``, ``present_on``,
    ``older_on`` and ``build`` set on it), with the templates and labs that name its reference,
    the hosts it can be pushed to (the Push to hosts dialog) and why it cannot be deleted
    ("" when it can)."""

    image: Image
    templates: list = field(default_factory=list)
    labs: list = field(default_factory=list)
    hosts: list[push.HostChoice] = field(default_factory=list)
    delete_refused: str = ""


@dataclass
class ReferencePull:
    """A pull started from a reference typed or named by a node: the image, the registry it comes
    from and the registries tried before it."""

    image: Image
    registry: Registry
    tried: list[str] = field(default_factory=list)


def newest_tag(tags: list[str]) -> str:
    """The tag a pull takes when none is given: ``latest``, else the newest of the list (which
    ``browse.list_tags`` sorts newest first)."""
    return "latest" if "latest" in tags else (tags[0] if tags else "")


class ImageCrud:
    """What ``user`` may do on the image library."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self):
        """Return the image library with the state of each image: every live image for
        administrators, the ready and pulling ones for a role that creates labs (the studio
        library, and the pulls they wait for)."""
        require_creator(self.user)
        images = Image.objects.live().select_related("registry").order_by("reference")
        if not is_administrator(self.user):
            images = images.filter(status__in=(Image.Status.READY, Image.Status.PULLING))
        return images

    def _admin(self) -> None:
        """Refuse anyone but an administrator (403 ``admin_only``)."""
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")

    def image(self, image_id, *, live: bool = True) -> Image:
        """Return image ``image_id`` of the library, its live copy unless ``live`` is False
        (administrators; 404 for an unknown id)."""
        self._admin()
        try:
            pk = int(image_id)
        except TypeError, ValueError:
            raise NotFound("No image matches the given id.") from None
        images = Image.objects.select_related("registry")
        image = (images.live() if live else images).filter(pk=pk).first()
        if image is None:
            raise NotFound("No image matches the given id.")
        return image

    def get(self, image_id) -> ImageDetail:
        """Return one live image as a Library row shows it, with the templates and labs that
        use it, the hosts it can be pushed to and whether it can be deleted (administrators)."""
        from apps.catalog.models import Template
        from apps.labs.models import Lab

        image = self.image(image_id)
        platform.with_platform([image])
        library.with_usage([image])
        reference = image.reference
        templates = (
            Template.objects.filter(Q(default_image=reference) | Q(images__reference=reference))
            .distinct()
            .order_by("name")
        )
        labs = Lab.objects.filter(nodes__image_reference=reference).distinct().order_by("name")
        return ImageDetail(
            image,
            list(templates),
            list(labs),
            push.host_choices(image) if image.status == Image.Status.READY else [],
            delete.refusal(image),
        )

    def delete(self, image_id) -> delete.DeletePlan:
        """Delete an image and its older copies with their archives (administrators), with the
        refusals of the Delete dialog (409 ``refused``): used by a template or a lab, being
        pulled, on a host or being sent to one."""
        image = self.image(image_id)
        try:
            return delete.delete_image(image)
        except delete.DeleteRefused as error:
            raise Conflict(str(error), code="refused") from None

    def check(self, image_id) -> update.CheckResult:
        """Check an image for an update in its registry now and record the result
        (administrators). 409 ``refused`` for an image that cannot be checked (uploaded, built,
        not ready, registry deleted); a registry that does not answer is a result not ``ok``
        with its message, the last known state kept."""
        image = self.image(image_id, live=False)
        if not update.is_checkable(image):
            raise Conflict(
                "Only live images pulled from a declared registry can be checked for updates.",
                code="refused",
            )
        return update.check_image(image)

    def repull(self, image_id) -> Image:
        """Pull the reference of an image again ("Pull again", administrators); the new copy
        replaces it once pulled. Returns the new image, ``pulling``. 409 ``refused`` for an image
        that cannot be pulled again, ``busy`` while a pull of the reference runs."""
        image = self.image(image_id, live=False)
        try:
            return update.start_repull(image, self.user)
        except update.RepullError as error:
            raise Conflict(str(error), code="refused") from None
        except PullInProgress:
            raise Conflict(f"{image.reference} is already being pulled.", code="busy") from None

    def platform_form(self, image: Image, data: Mapping | None = None) -> ImagePlatformForm:
        """Return the vendor and OS form of ``image``, bound to ``data`` when given."""
        return ImagePlatformForm(data, instance=image, derived=platform.derived(image))

    def set_platform(self, image_id, data: Mapping) -> Image:
        """Set the vendor and the OS / model of an image, or clear them with empty values: the
        derived ones then show again (administrators). A field left out keeps its value.
        ``Invalid`` carries the bound form."""
        image = self.image(image_id)
        current = {"vendor": image.vendor, "os_model": image.os_model}
        form = self.platform_form(image, {**current, **form_strings(data, PLATFORM_FIELDS)})
        if not form.is_valid():
            raise invalid_form(form, "The vendor and OS were not saved.")
        changes = events.saved_changes(form.instance, PLATFORM_FIELDS)
        saved = form.save()
        if changes:
            events.record("image.changed", f"Image {image.reference}", changes=changes)
        return saved

    def pull(self, data: Mapping) -> Image:
        """Pull an image into the library (administrators): ``registry`` (id), ``repository``,
        ``tag``. Returns the image, ``pulling``."""
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")
        form = PullForm(
            {
                "registry": text_arg(data, "registry"),
                "repository": text_arg(data, "repository"),
                "tag": text_arg(data, "tag"),
            }
        )
        if not form.is_valid():
            raise invalid_form(form, "The pull was not started.")
        try:
            return start_pull(form.target, self.user)
        except PullInProgress:
            message = f"{form.target.reference} is already being pulled."
            form.add_error("repository", message)
            raise Conflict(message, code="busy", form=form) from None

    def pull_folder(self, data: Mapping) -> FolderPull:
        """Pull several images of one registry at once (administrators): ``registry`` (id),
        ``repositories`` (a list of paths, 50 at most) and ``tag`` (one tag for all; empty: each
        takes its ``latest``, else its newest tag). A reference already being pulled, an image with
        no tag and a bad name are reported, not fatal: the others are started."""
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")
        registry = Registry.objects.filter(pk=str(data.get("registry") or "0")).first()
        if registry is None:
            raise NotFound("Choose a declared registry.")
        repositories = [r.strip() for r in data.get("repositories") or [] if r and r.strip()]
        repositories = list(dict.fromkeys(repositories))
        if not repositories:
            raise Invalid("Tick at least one image.")
        if len(repositories) > MAX_FOLDER_IMAGES:
            raise Invalid(f"Pull {MAX_FOLDER_IMAGES} images at most at once.")
        wanted = text_arg(data, "tag").strip()
        result = FolderPull()
        for repository in repositories:
            try:
                path = PullTarget.build(registry, repository, "latest").path
                tag = wanted or newest_tag(browse.list_tags(registry, path).items)
                if not tag:
                    result.failed.append((repository, "no tag found: type it in the dialog"))
                    continue
                target = PullTarget.build(registry, repository, tag)
            except InvalidReference as error:
                result.failed.append((repository, str(error)))
                continue
            try:
                result.started.append(start_pull(target, self.user))
            except PullInProgress:
                result.running.append(target.reference)
        return result

    def pull_reference(self, reference: str) -> ReferencePull:
        """Pull an image named by its reference (``postgres:18-alpine``, ``ghcr.io/x/y:1``), as
        the studio asks for an image that is not in the library (administrators).

        A reference that names its registry is pulled from it (409 ``no_registry`` when it is not
        declared: add it on the Images page). A reference without one is looked for in the
        declared registries, Docker Hub and the default first, skipping a registry whose last
        test failed: the first that has the repository and the tag pulls it. 409 ``not_found``
        names the registries tried; 409 ``busy`` says it is already being pulled.
        """
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")
        try:
            host, path, tag = split_reference(reference)
        except InvalidReference as error:
            raise Invalid(str(error)) from None
        if not path:
            raise Invalid("Give the image to pull.")
        tag = tag or "latest"
        if host:
            registry = find_registry(host)
            if registry is None:
                raise Conflict(
                    f"The registry {host} is not declared in NetStudio: add it on the Images"
                    " page (Registries tab), then pull the image.",
                    code="no_registry",
                    details={"host": host},
                )
            candidates = [registry]
        else:
            candidates = list(Registry.objects.default_first())
        tried: list[str] = []
        for registry in candidates:
            if registry.last_test_ok is False:
                continue
            try:
                target = PullTarget.build(registry, path, tag)
            except InvalidReference:
                continue
            tried.append(registry.name)
            if tag not in browse.list_tags(registry, target.path).items:
                continue
            try:
                return ReferencePull(start_pull(target, self.user), registry, tried)
            except PullInProgress:
                raise Conflict(
                    f"{target.reference} is already being pulled.", code="busy"
                ) from None
        where = ", ".join(tried) or "no registry that answers"
        raise Conflict(
            f"{path}:{tag} was not found in {where}. Declare the registry that has it on the Images"
            " page, or check the name and the tag.",
            code="not_found",
            details={"tried": tried},
        )
