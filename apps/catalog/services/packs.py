"""Catalog services of the packs (provisioning): save, files, usage, delete, order.

A pack holds files and steps. The steps are checked as a list of objects here; the full check of
each step type is ``validate_steps`` (provisioning 2.3), plugged into ``check_steps``.
A pack a stack uses cannot be deleted (``StackPack.pack`` is ``PROTECT``).
"""

from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import ProtectedError, Q
from django.utils.text import slugify

from apps.catalog.models import Pack, PackFile, PackVersion, Stack, StackPack
from apps.catalog.models.pack import MAX_FILE_SIZE, validate_file_name
from apps.catalog.services.provision_steps import validate_steps
from apps.catalog.services.step_text import content_type_for
from apps.core import events


class PackInUse(Exception):
    """A stack or a lab applies the pack: remove it from them first."""


@dataclass
class PackUsage:
    """The stacks and the labs that apply a pack."""

    stacks: list[str] = field(default_factory=list)
    labs: list[str] = field(default_factory=list)

    @property
    def stack_count(self) -> int:
        """Number of stacks that apply the pack."""
        return len(self.stacks)

    @property
    def in_use(self) -> bool:
        """True when a stack or a lab applies the pack: it cannot be deleted."""
        return bool(self.stacks or self.labs)

    @property
    def text(self) -> str:
        """``2 stacks and 1 lab``, for the pages."""
        parts = [
            f"{len(names)} {kind}{'s' if len(names) != 1 else ''}"
            for kind, names in (("stack", self.stacks), ("lab", self.labs))
            if names
        ]
        return " and ".join(parts)


def check_steps(steps) -> list[str]:
    """Return the problems of the steps of a pack (empty when fine).

    A pack is written before the stack that applies it, so the members and secrets a
    ``${node:..}`` names are not checked here: the stack form checks the whole sequence.
    """
    return validate_steps(steps)


def legacy_version(pack: Pack) -> PackVersion:
    """Return the ``legacy`` version of ``pack`` (its own steps and files), made when missing."""
    version, _ = PackVersion.objects.get_or_create(
        pack=pack, commit=PackVersion.LEGACY, defaults={"steps": pack.steps or []}
    )
    return version


def save_pack(pack: Pack, user=None) -> Pack:
    """Check and save ``pack``."""
    if not pack.slug:
        pack.slug = slugify(pack.name)[:100]
    problems = check_steps(pack.steps)
    if problems:
        raise ValidationError({"steps": problems})
    pack.full_clean()
    pack.updated_by = user if user is not None and user.is_authenticated else None
    code = "pack.changed" if pack.pk else "pack.created"
    changes = events.saved_changes(pack)
    pack.save()
    events.record(code, f"Pack {pack.name}", changes=changes)
    version = legacy_version(pack)
    if version.steps != pack.steps:
        version.steps = pack.steps
        version.save(update_fields=["steps"])
    return pack


def usage(pack: Pack) -> PackUsage:
    """Return the labs that apply ``pack``. A stack has no default pack since 2026-11-04: a
    ``StackPack`` row left from before counts for nothing (``stacks`` stays empty)."""
    from apps.labs.models import Lab

    labs = Lab.objects.filter(pack_links__pack=pack).order_by("name")
    return PackUsage(labs=list(labs.values_list("name", flat=True)))


def pack_rows(stack: Stack | None = None, search: str = "", used: str = "") -> list[dict]:
    """Rows of the Packs section of the catalog: each pack, its file count and its stacks.
    ``search`` keeps the packs whose name, description or folder holds it (any case); ``used``:
    ``"used"`` the packs a lab applies, ``"unused"`` the others. Each row also gives what its
    folded detail shows: the labs (objects, for links) and the names of the versions read."""
    from apps.labs.models import Lab

    rows = []
    queryset = Pack.objects.select_related("source").prefetch_related("for_stacks")
    if stack is not None:
        queryset = queryset.filter(for_stacks=stack)
    search = search.strip()
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search)
            | Q(description__icontains=search)
            | Q(folder__icontains=search)
        )
    if used == "used":
        queryset = queryset.filter(lab_links__isnull=False).distinct()
    elif used == "unused":
        queryset = queryset.filter(lab_links__isnull=True)
    names, tones = stack_tones()
    for pack in queryset.order_by("name"):
        files, steps = summary(pack)
        version = current_version(pack)
        rows.append(
            {
                "pack": pack,
                "file_count": files,
                "step_count": steps,
                "version": version,
                "sections": section_summary(version, names, tones),
                "for_stacks": list(pack.for_stacks.all()),
                "usage": usage(pack),
                "labs": list(Lab.objects.filter(pack_links__pack=pack).order_by("name")),
                "versions": [
                    v for v in pack.versions.exclude(commit=PackVersion.LEGACY).order_by("-read_at")
                ],
            }
        )
    return rows


def stack_tones() -> tuple[dict[str, str], dict[str, int]]:
    """The name and the colour (0 to 5, in the order of the Templates page) of each stack, so a
    stack has the same colour on every pack page."""
    stacks = list(Stack.objects.arolo_first().values_list("slug", "name"))
    return dict(stacks), {slug: index % 6 for index, (slug, _) in enumerate(stacks)}


def section_summary(version: PackVersion | None, names: dict, tones: dict) -> list[dict]:
    """The sections of ``version`` for the lists: ``[{"slug", "name", "steps",
    "tone"}]`` in the order of the Templates page; ``tone`` (0 to 5) colours a stack the same way
    on every row."""
    if version is None:
        return []
    sections = version.all_sections
    order = sorted(sections, key=lambda slug: (tones.get(slug, 99), slug))
    return [
        {
            "slug": slug,
            "name": names.get(slug, slug),
            "steps": len(sections[slug]),
            "tone": tones.get(slug, 5),
        }
        for slug in order
    ]


def delete_pack(pack: Pack) -> None:
    """Delete a pack no lab applies (its ``StackPack`` rows left from before go with it); raise
    ``PackInUse`` when a lab applies it."""
    try:
        with transaction.atomic():
            StackPack.objects.filter(pack=pack).delete()
            pack.delete()
            events.record("pack.deleted", f"Pack {pack.name}")
    except ProtectedError:
        raise PackInUse(
            f"Pack {pack.name} is used by {usage(pack).text}: remove it from them first."
        ) from None


def put_file(pack: Pack, name: str, data: bytes) -> tuple[PackFile, bool]:
    """Add the file ``name`` to ``pack``, or replace its bytes; return it and ``created``."""
    validate_file_name(name)
    if len(data) > MAX_FILE_SIZE:
        raise ValidationError("A pack file is at most 10 MB.")
    version = legacy_version(pack)
    file = PackFile.objects.filter(version=version, name=name).first()
    created = file is None
    if file is None:
        file = PackFile(pack=pack, name=name)
    file.version = version
    file.set_content(data)
    file.save()
    Pack.objects.filter(pk=pack.pk).update(updated_at=file.updated_at)
    events.record("pack.changed", f"Pack {pack.name}", changes=[(f"File {name}", "", "saved")])
    return file, created


def delete_file(pack: Pack, file: PackFile) -> None:
    """Remove ``file`` from ``pack``."""
    file.delete()
    change = (f"File {file.name}", "", "deleted")
    events.record("pack.changed", f"Pack {pack.name}", changes=[change])
    Pack.objects.filter(pk=pack.pk).update(updated_at=file.updated_at)


def set_stack_packs(stack: Stack, pack_ids: list[int]) -> None:
    """Make ``stack`` apply exactly ``pack_ids``, in that order. An unknown id, or a pack that is
    not written for ``stack``, is ignored."""
    known = set(Pack.objects.filter(pk__in=pack_ids, for_stacks=stack).values_list("pk", flat=True))
    ordered = [
        pk for index, pk in enumerate(pack_ids) if pk in known and pk not in pack_ids[:index]
    ]
    with transaction.atomic():
        StackPack.objects.filter(stack=stack).exclude(pack_id__in=ordered).delete()
        for position, pk in enumerate(ordered):
            StackPack.objects.update_or_create(
                stack=stack, pack_id=pk, defaults={"position": position}
            )


def stack_packs(stack: Stack) -> list[Pack]:
    """The packs of ``stack``, in the order they run."""
    links = StackPack.objects.filter(stack=stack).select_related("pack").order_by("position", "pk")
    return [link.pack for link in links]


def packs_for(stack: Stack):
    """The packs written for ``stack``, by name."""
    return Pack.objects.filter(for_stacks=stack).select_related("source").order_by("name")


def _position(value: str) -> int | None:
    """Parse a posted position: a positive integer, else None (the pack is not used)."""
    try:
        number = int(str(value).strip())
    except ValueError:
        return None
    return number if number > 0 else None


def posted_pack_ids(posted, stack: Stack | None = None) -> list[int]:
    """The pack ids numbered in a stack form POST, by position then id; with ``stack``, only the
    packs written for it."""
    chosen = []
    candidates = (
        packs_for(stack) if stack is not None and stack.pk else Pack.objects.order_by("name")
    )
    if stack is not None and not stack.pk:
        candidates = Pack.objects.none()
    for pack in candidates:
        position = _position(posted.get(f"pack_{pack.pk}", ""))
        if position is not None:
            chosen.append((position, pack.pk))
    return [pk for _, pk in sorted(chosen)]


def editor_packs(only: Pack | None = None) -> list[dict]:
    """Return the packs and their files (name, size, content type) for the steps editor, which
    offers the file of a request in lists: every pack of the catalog, or only ``only`` (the pack
    page)."""
    rows = [only] if only is not None and only.pk else Pack.objects.order_by("name")
    out = []
    for pack in rows:
        version = current_version(pack)
        files = sorted(version.files.all(), key=lambda f: f.name) if version else []
        out.append(
            {
                "id": pack.pk,
                "name": pack.name,
                "files": [
                    {"name": f.name, "size": f.size, "content_type": content_type_for(f.name)}
                    for f in files
                ],
            }
        )
    return out


def version_layout(pack: Pack, version: PackVersion) -> dict[str, bytes]:
    """Return ``pack`` at ``version`` as laid out in a repository, relative to its folder:
    ``pack.json`` (name, description, one section of steps per stack) and ``files/<name>``:
    what ``pack_git`` reads."""
    import json

    meta = {
        "name": pack.name,
        "description": pack.description,
        "stacks": {slug: {"steps": steps} for slug, steps in sorted(version.all_sections.items())},
    }
    if version.template_sections:
        meta["templates"] = dict(sorted(version.template_sections.items()))
    text = json.dumps(meta, indent=2, ensure_ascii=False, sort_keys=True)
    files = {"pack.json": (text + "\n").encode()}
    for file in version.files.all():
        files[f"files/{file.name}"] = bytes(file.content)
    return files


def current_version(pack: Pack) -> PackVersion | None:
    """The version of ``pack`` the lists show: its own content (``legacy``) without a Git source,
    else the newest version read; None when none is read yet."""
    if pack.source_id is None:
        return legacy_version(pack)
    return (
        PackVersion.objects.filter(pack=pack)
        .exclude(commit=PackVersion.LEGACY)
        .order_by("-read_at")
        .prefetch_related("files")
        .first()
    )


def summary(pack: Pack) -> tuple[int, int]:
    """Return ``(files, steps)`` of ``pack`` for the lists (its current version); ``(0, 0)`` when
    no version is read yet."""
    version = current_version(pack)
    if version is None:
        return 0, 0
    return len(version.files.all()), version.step_count


class PackStacksRefused(Exception):
    """The stacks a pack is written for cannot change like that; the message says why."""


def stack_uses(pack: Pack, stack: Stack) -> list[str]:
    """Say where an instance of ``stack`` receives ``pack``: the labs that apply the pack and
    have an instance of ``stack``. Empty when nothing uses it there."""
    from apps.labs.models import LabStack

    lines = []
    instances = LabStack.objects.filter(stack=stack, lab__pack_links__pack=pack)
    for instance in instances.select_related("lab").order_by("lab__name", "name"):
        lines.append(f"instance {instance.name} of lab {instance.lab.name}")
    return lines


def check_stacks(pack: Pack, stacks) -> list[str]:
    """Return the problems of making ``pack`` written for ``stacks``: none picked, or a stack taken
    away while it (or one of its instances) still applies the pack."""
    stacks = list(stacks)
    if not stacks:
        return ["Pick at least one stack the pack is written for."]
    if not pack.pk:
        return []
    keep = {stack.pk for stack in stacks}
    problems = []
    for stack in pack.for_stacks.exclude(pk__in=keep):
        where = stack_uses(pack, stack)
        if where:
            problems.append(
                f"{pack.name} cannot leave {stack.name}: "
                + "; ".join(where)
                + ". Remove it there first."
            )
    return problems


def set_pack_stacks(pack: Pack, stacks) -> None:
    """Make ``pack`` written for ``stacks``; ``PackStacksRefused`` says why not."""
    stacks = list(stacks)
    problems = check_stacks(pack, stacks)
    if problems:
        raise PackStacksRefused(" ".join(problems))
    pack.for_stacks.set(stacks)


def content(pack: Pack) -> tuple[list, set[str]]:
    """Return the steps and the file names of the current version of ``pack`` (what a stack form
    checks a sequence against): empty when no version is read yet."""
    version = current_version(pack)
    if version is None:
        return [], set()
    return version.all_steps(), {file.name for file in version.files.all()}
