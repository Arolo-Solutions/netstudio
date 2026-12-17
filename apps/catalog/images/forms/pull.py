"""Pull dialog form.

The administrator picks a registry, a repository and a tag, or types a full reference in the
repository field (``ghcr.io/nokia/srlinux:25.7.1``): its registry host and its tag then win
over the registry and tag fields. The host must be a declared registry whose last
connection test did not fail (such a registry shows disabled, "(connection error)").
"""

from django import forms

from apps.catalog.images.services.reference import (
    InvalidReference,
    PullTarget,
    find_registry,
    split_reference,
)
from apps.catalog.models import Registry


class PullChoice:
    """The dialog values read without failing: what the browse fragments need."""

    def __init__(self, registry: Registry | None, repository: str, tag: str) -> None:
        """Read a typed reference in ``repository``; keep the error when it is not one."""
        self.registry = registry
        self.path = ""
        self.tag = tag.strip()
        self.error = ""
        self.field = "repository"
        try:
            host, path, typed_tag = split_reference(repository)
        except InvalidReference as exc:
            self.error = str(exc)
            return
        if host:
            self.registry = find_registry(host)
            if self.registry is None:
                self.error = f"No registry {host} is declared: add it in the Registries tab."
                return
        if self.registry is not None and self.registry.last_test_ok is False:
            self.error = (
                f"{self.registry.name} failed its last connection test: test it again in the "
                "Registries tab."
            )
            self.field = "registry"
            return
        self.path = path
        self.tag = typed_tag or self.tag

    def target(self) -> PullTarget | None:
        """The pull target, or None (``error`` and ``field`` then say why)."""
        if self.error or self.registry is None or not self.path:
            return None
        if not self.tag:
            self.error, self.field = "Choose a tag.", "tag"
            return None
        try:
            return PullTarget.build(self.registry, self.path, self.tag)
        except InvalidReference as exc:
            self.error, self.field = str(exc), exc.field
            return None


class PullForm(forms.Form):
    """Registry, repository and tag of a pull; ``target`` is set once valid."""

    registry = forms.ModelChoiceField(
        queryset=Registry.objects.all(),
        empty_label=None,
        error_messages={"invalid_choice": "Choose a declared registry."},
    )
    repository = forms.CharField(
        max_length=400, error_messages={"required": "Choose or type a repository."}
    )
    tag = forms.CharField(max_length=128, required=False)

    target: PullTarget | None = None

    def clean(self) -> dict:
        """Read a typed reference and build the pull target."""
        cleaned = super().clean()
        if self.errors:
            return cleaned
        choice = PullChoice(cleaned["registry"], cleaned["repository"], cleaned.get("tag", ""))
        self.target = choice.target()
        if self.target is None:
            self.add_error(choice.field, choice.error or "Choose or type a repository.")
        return cleaned
