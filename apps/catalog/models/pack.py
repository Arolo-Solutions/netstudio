"""Packs: files and provisioning steps a stack applies to its tool (provisioning).

A pack holds the files a tool needs once it runs (models, transforms, MIBs, an archive to
import) and its own steps, in the same format as ``Stack.steps``. A stack lists the packs it
applies, in order (``StackPack``): the steps of the packs follow the steps of the stack.
Administrators write packs; ``PackFile`` keeps the bytes in PostgreSQL (up to 10 MB each).
"""

import hashlib
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import slugify

#: Largest file of a pack, in bytes.
MAX_FILE_SIZE = 10 * 1024 * 1024

#: A file name: relative path of letters, digits, ``._-`` and ``/``, no ``..``.
FILE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*\Z")


def validate_file_name(name: str) -> None:
    """Refuse a name that is empty, absolute, or climbs out of the pack with ``..``."""
    if not FILE_NAME_PATTERN.match(name) or ".." in name.split("/") or "." in name.split("/"):
        raise ValidationError(
            "Use letters, digits, . _ - and / (a relative path, no .. segment).",
            code="invalid_file_name",
        )


class Pack(models.Model):
    """A pack: a name, its steps (JSON list) and its files.

    A pack of a Git source (``source`` set) is one folder of that repository; its content is read
    in ``PackVersion`` rows. Until a source is set, its own ``steps`` and ``files`` are its content
    (version ``legacy``, ``PackVersion.LEGACY``).
    """

    source = models.ForeignKey(
        "catalog.PackSource",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="packs",
    )
    folder = models.CharField(
        max_length=255,
        blank=True,
        help_text="Folder of the pack in its repository (empty: the root).",
    )

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(
        max_length=100, unique=True, help_text="Set from the name at creation, never changed."
    )
    description = models.CharField(max_length=300, blank=True)
    for_stacks = models.ManyToManyField(
        "catalog.Stack",
        blank=True,
        related_name="packs_for",
        help_text="The stacks the pack is written for (at least one): only"
        " they offer it, and an instance of another stack cannot apply it.",
    )
    steps = models.JSONField(
        default=list,
        blank=True,
        help_text="Provisioning steps of the pack, same format as the steps of a stack.",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_packs",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "packs"
        ordering = ["name"]

    def __str__(self) -> str:
        """Return the pack name."""
        return self.name

    def save(self, *args, **kwargs) -> None:
        """Set the slug from the name at creation."""
        if not self.slug:
            self.slug = slugify(self.name)[:100]
        super().save(*args, **kwargs)


class PackVersion(models.Model):
    """A pack read at one commit: its steps and its files, never changed afterwards.

    The content of a commit cannot change, so it is read once and kept. ``commit`` is the 40 hex
    digits, or ``LEGACY`` for the content a pack had before it had a Git source.

    One pack is one demo: a version read from Git holds one section of steps per stack
    (``sections``); an instance runs the section of its stack. A ``legacy``
    version keeps one list (``steps``) for every stack the pack is written for.
    """

    LEGACY = "legacy"

    pack = models.ForeignKey(Pack, on_delete=models.CASCADE, related_name="versions")
    commit = models.CharField(max_length=40)
    refs = models.JSONField(
        default=list, blank=True, help_text="Tags and branches that pointed to the commit."
    )
    steps = models.JSONField(
        default=list, blank=True, help_text="Steps of a legacy version, for each of its stacks."
    )
    sections = models.JSONField(
        default=dict,
        blank=True,
        help_text="Steps of a version read from Git, by stack slug: {slug: [steps]}.",
    )
    template_sections = models.JSONField(
        default=dict,
        blank=True,
        help_text="Sections of node templates, run against each node of the template once it"
        ' is up: {template slug: {"api": {"url", "insecure_tls"}, "steps": [steps]}}.',
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pack_versions"
        ordering = ["-read_at"]
        constraints = [
            models.UniqueConstraint(fields=["pack", "commit"], name="pack_version_unique"),
        ]

    def __str__(self) -> str:
        """Return ``<pack> @ <short commit>``."""
        return f"{self.pack} @ {self.short}"

    @property
    def is_legacy(self) -> bool:
        """True for the content of a pack without a Git source."""
        return self.commit == self.LEGACY

    @property
    def short(self) -> str:
        """The first 10 characters of the commit (``legacy`` as is)."""
        return self.commit[:10]

    @property
    def all_sections(self) -> dict[str, list]:
        """The steps by stack slug: the sections, or for a ``legacy`` version its steps for each
        stack the pack is written for."""
        if self.is_legacy:
            steps = list(self.steps or [])
            return {slug: steps for slug in self.pack.for_stacks.values_list("slug", flat=True)}
        return {slug: list(steps or []) for slug, steps in (self.sections or {}).items()}

    def steps_for(self, stack) -> list:
        """The steps an instance of ``stack`` runs: the section of its stack, none without one."""
        if self.is_legacy:
            ok = self.pack.for_stacks.filter(pk=stack.pk).exists()
            return list(self.steps or []) if ok else []
        return list((self.sections or {}).get(stack.slug) or [])

    def has_section(self, stack) -> bool:
        """True when an instance of ``stack`` receives this version (its files and its section,
        even an empty one); a ``legacy`` version reaches each stack the pack is written for."""
        if self.is_legacy:
            return self.pack.for_stacks.filter(pk=stack.pk).exists()
        return stack.slug in (self.sections or {})

    def all_steps(self) -> list:
        """Every step of the version, section after section (to find the files they send)."""
        if self.is_legacy:
            return list(self.steps or [])
        return [step for steps in (self.sections or {}).values() for step in steps or []]

    @property
    def step_count(self) -> int:
        """Top-level steps of the version, all sections together."""
        return len(self.all_steps())


class PackFile(models.Model):
    """A file of a pack: its path in the pack, its bytes, size and SHA-256.

    ``version`` is the ``PackVersion`` the file belongs to (always set: see migration 0024).
    """

    pack = models.ForeignKey(Pack, on_delete=models.CASCADE, related_name="files")
    version = models.ForeignKey(
        PackVersion, on_delete=models.CASCADE, null=True, blank=True, related_name="files"
    )
    name = models.CharField(max_length=200, validators=[validate_file_name])
    content = models.BinaryField()
    size = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pack_files"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["version", "name"], name="pack_file_name_unique"),
        ]

    def __str__(self) -> str:
        """Return the file name."""
        return self.name

    def set_content(self, data: bytes) -> None:
        """Set the bytes, then the size and the SHA-256 that follow them."""
        self.content = data
        self.size = len(data)
        self.sha256 = hashlib.sha256(data).hexdigest()

    def clean(self) -> None:
        """Refuse a file over ``MAX_FILE_SIZE``."""
        if len(bytes(self.content or b"")) > MAX_FILE_SIZE:
            raise ValidationError({"content": "A pack file is at most 10 MB."})


class StackPack(models.Model):
    """A pack a stack applies, at a position: lower positions run first."""

    stack = models.ForeignKey("catalog.Stack", on_delete=models.CASCADE, related_name="pack_links")
    pack = models.ForeignKey(Pack, on_delete=models.PROTECT, related_name="stack_links")
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "stack_packs"
        ordering = ["position", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["stack", "pack"], name="stack_pack_unique"),
        ]

    def __str__(self) -> str:
        """Return ``stack: pack``."""
        return f"{self.stack_id}: {self.pack_id}"
