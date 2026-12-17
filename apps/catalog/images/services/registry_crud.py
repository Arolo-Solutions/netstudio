"""The registries of the image library, once, for the Registries tab, the pull dialog, the REST
API and the MCP tools: list, add, change, delete, test the connection, and browse the
repositories and the tags of one.

``RegistryCrud(user)`` is for administrators. The values are checked by ``RegistryForm``, the
form of the registry dialog, whatever the caller: the API turns its JSON into the same post, so
a value is refused the same way everywhere. The password or token (``secret``) is write-only:
taken, stored encrypted, never returned; left out on a change it is kept, unless the URL or the
authentication type changes (the form then asks for it again).

Saving a registry tests it, as the dialog does, so its last test is current at once.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import QuerySet

from apps.catalog.images.forms.pull import PullChoice
from apps.catalog.images.forms.registry import RegistryForm
from apps.catalog.images.services import browse, library
from apps.catalog.images.services.reference import InvalidReference, PullTarget
from apps.catalog.images.services.registry import CheckResult, check_registry
from apps.catalog.models import Image, Registry
from apps.core import events
from apps.core.args import form_strings
from apps.core.errors import Forbidden, NotFound, invalid_form
from apps.labs.services.access import is_administrator

#: The fields of the registry dialog; ``secret`` is the write-only password or token.
REGISTRY_FIELDS = ("name", "url", "auth", "username", "secret")
#: What a new registry starts with when left out, as the dialog shows it.
NEW_REGISTRY_DEFAULTS = {"auth": Registry.Auth.ANONYMOUS}


def search_repositories(registry: Registry | None, query: str) -> browse.BrowseResult:
    """The repositories of ``registry`` for ``query`` (a name, a prefix ``netos/``, or a full
    reference naming another declared registry), as the pull dialog lists them: images and
    folders, 50 at most (``truncated`` says when there are more)."""
    if registry is None:
        return browse.BrowseResult(message="Declare a registry first.")
    choice = PullChoice(registry, query, "")
    if choice.error:
        return browse.BrowseResult(message=choice.error)
    return browse.search_repositories(choice.registry, choice.path, tree=True)


@dataclass
class TagList:
    """The tags of a repository as the pull dialog lists them: the registry and the API path
    they were read from, the tags (newest first), the tag a pull takes by default, the tags
    already in the library, or the message that says why there are none."""

    registry: Registry | None
    path: str = ""
    result: browse.BrowseResult = field(default_factory=browse.BrowseResult)
    default: str = ""
    pulled: set[str] = field(default_factory=set)


def list_tags(registry: Registry | None, repository: str) -> TagList:
    """The tags of ``repository`` (a path in ``registry``, or a full reference naming its
    registry) for the pull dialog, with what is already in the library."""
    choice = PullChoice(registry, repository, "")
    listing = TagList(choice.registry)
    if choice.error or choice.registry is None or not choice.path:
        listing.result = browse.BrowseResult(message=choice.error or "Give the repository.")
        return listing
    try:
        target = PullTarget.build(choice.registry, choice.path, "latest")
    except InvalidReference as error:
        listing.result = browse.BrowseResult(message=str(error))
        return listing
    listing.path = target.path
    listing.result = browse.list_tags(choice.registry, target.path)
    tags = listing.result.items
    listing.default = "latest" if "latest" in tags else (tags[0] if tags else "")
    listing.pulled = set(
        Image.objects.live()
        .filter(repository=target.image_repository, status=Image.Status.READY)
        .values_list("tag", flat=True)
    )
    return listing


def registry_values(registry: Registry) -> dict[str, str]:
    """Return the values of ``registry`` as its dialog posts them (no secret: an empty one keeps
    the stored one)."""
    return {
        "name": registry.name,
        "url": registry.url,
        "auth": registry.auth,
        "username": registry.username,
        "secret": "",
    }


class RegistryCrud:
    """What ``user`` may do on the registries (administrators)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _admin(self) -> None:
        """Refuse anyone but an administrator (403 ``admin_only``)."""
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")

    def list(self) -> QuerySet[Registry]:
        """Return the registries, default first then by name, each with ``live_images``."""
        self._admin()
        return library.registries_with_counts()

    def get(self, registry_id) -> Registry:
        """Return registry ``registry_id`` with ``live_images`` (404 for an unknown id)."""
        self._admin()
        try:
            pk = int(registry_id)
        except TypeError, ValueError:
            raise NotFound("No registry matches the given id.") from None
        registry = library.registries_with_counts().filter(pk=pk).first()
        if registry is None:
            raise NotFound("No registry matches the given id.")
        return registry

    def _saved(self, form: RegistryForm, message: str) -> tuple[Registry, CheckResult]:
        """Save a valid ``form`` and test the registry with the saved values."""
        if not form.is_valid():
            raise invalid_form(form, message)
        code = "registry.changed" if form.instance.pk else "registry.created"
        changes = events.saved_changes(form.instance)
        registry = form.save()
        events.record(code, f"Registry {registry.name}", changes=changes)
        result = self._test(registry)
        return self.get(registry.pk), result

    def create(self, data: Mapping) -> tuple[Registry, CheckResult]:
        """Declare a registry (administrators): ``name``, ``url``, ``auth`` (default
        ``anonymous``), ``username`` and ``secret`` with credentials. Returns it with the result
        of its connection test. ``Invalid`` carries the bound form."""
        self._admin()
        form = RegistryForm({**NEW_REGISTRY_DEFAULTS, **form_strings(data, REGISTRY_FIELDS)})
        return self._saved(form, "The registry was not saved.")

    def update(self, registry_id, data: Mapping) -> tuple[Registry, CheckResult]:
        """Change a registry (administrators): a field left out keeps its value, ``secret`` left
        out or empty keeps the stored one unless the URL or the authentication type changes.
        Returns it with the result of its connection test. ``Invalid`` carries the bound
        form."""
        registry = self.get(registry_id)
        values = {**registry_values(registry), **form_strings(data, REGISTRY_FIELDS)}
        form = RegistryForm(values, instance=registry)
        return self._saved(form, "The registry was not saved.")

    def delete(self, registry_id) -> str:
        """Delete a registry (administrators); the images pulled from it stay in the library,
        without their registry (they can no longer be checked or pulled again). Returns its
        name."""
        self.get(registry_id)
        with transaction.atomic():
            registry = Registry.objects.select_for_update().filter(pk=int(registry_id)).first()
            if registry is None:
                raise NotFound("No registry matches the given id.")
            name = registry.name
            registry.delete()
            events.record("registry.deleted", f"Registry {name}")
        return name

    @staticmethod
    def _test(registry: Registry) -> CheckResult:
        """Test ``registry`` with its stored credentials and record the result."""
        return check_registry(registry)

    def test(self, registry_id) -> tuple[Registry, CheckResult]:
        """Test the connection of a saved registry with its stored credentials and record the
        result (administrators), as Test on the Registries tab."""
        registry = self.get(registry_id)
        result = self._test(registry)
        return self.get(registry.pk), result

    def repositories(self, registry_id, query: str = "") -> browse.BrowseResult:
        """The repositories of a registry for ``query``, as the pull dialog lists them
        (administrators)."""
        return search_repositories(self.get(registry_id), query)

    def tags(self, registry_id, repository: str) -> TagList:
        """The tags of a repository of a registry, as the pull dialog lists them
        (administrators)."""
        return list_tags(self.get(registry_id), repository)
