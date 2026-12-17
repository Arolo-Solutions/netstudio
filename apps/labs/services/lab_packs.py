"""The packs a lab applies (one pack per demo).

The demo is chosen once for the lab (``LabPack``): an ordered list of packs, each pinned to one
version. Each stack instance of the lab receives, from each pack, the section of its stack and
the files of the pack; a pack without a section for its stack does not reach it, and an
instance can be left out of a pack (``LabPack.excluded``: two Collectors, one per site). A
stack has no default pack: a lab starts with none. The provisioning, the
Packs tab, the instance panel and the Export read this.
"""

from django.db import transaction

from apps.catalog.models import Pack, PackVersion, Stack
from apps.catalog.services import pack_git
from apps.catalog.services import packs as catalog_packs
from apps.catalog.services.provision_steps import StepsContext, validate_steps
from apps.gitsync.services.errors import GitError
from apps.labs.models import Lab, LabPack, LabStack


class PacksRefused(Exception):
    """The choice of packs is refused; the message says why."""


class PackNotRead(Exception):
    """A pack of the lab has no version read from its repository yet; the message says so."""


def links(lab: Lab) -> list[LabPack]:
    """Return the packs of ``lab`` (``LabPack``), in the order they run."""
    return list(
        LabPack.objects.filter(lab=lab)
        .select_related("pack", "pack__source")
        .prefetch_related("excluded")
        .order_by("position", "pk")
    )


def lab_packs(lab: Lab) -> list[Pack]:
    """Return the packs ``lab`` applies, in the order they run."""
    return [link.pack for link in links(lab)]


def version_of(link: LabPack) -> PackVersion:
    """Return the version of the pack that the lab of ``link`` applies (no network, no write).

    The pinned one; else, for a pack without a Git source, its ``legacy`` content; else the
    newest version already read. ``PackNotRead`` when there is none.
    """
    pack = link.pack
    versions = PackVersion.objects.filter(pack=pack).prefetch_related("files")
    if link.commit:
        found = versions.filter(commit=link.commit).first()
        if found is None:
            raise PackNotRead(f"{pack.name} {link.ref or link.commit[:10]} is not read.")
        return found
    if pack.source_id is None:
        return catalog_packs.legacy_version(pack)
    found = versions.exclude(commit=PackVersion.LEGACY).order_by("-read_at").first()
    if found is None:
        raise PackNotRead(f"{pack.name} has no version read yet: choose one.")
    return found


def version_or_none(link: LabPack) -> PackVersion | None:
    """The version the lab applies for the pack of ``link``, None when it is not read yet."""
    try:
        return version_of(link)
    except PackNotRead:
        return None


def applied(instance: LabStack, *, strict: bool = False) -> list[tuple[Pack, PackVersion]]:
    """Return ``(pack, version)`` for each pack of the lab that reaches ``instance`` (its version
    has a section for the stack of the instance, and the instance is not left out of it), in
    the order they run.

    A pack with no version to apply is left out, or raises ``PackNotRead`` when ``strict`` and
    the pack is written for the stack of the instance.
    """
    rows = []
    for link in links(instance.lab):
        if instance.pk in _excluded(link):
            continue
        try:
            version = version_of(link)
        except PackNotRead:
            if strict and link.pack.for_stacks.filter(pk=instance.stack_id).exists():
                raise
            continue
        if version.has_section(instance.stack):
            rows.append((link.pack, version))
    return rows


def _version_label(version: PackVersion | None, pin: dict | None) -> str:
    """The version alone, for a column that already names the pack: ``v1 · a1b2c3d``."""
    if version is None:
        return ""
    if version.is_legacy:
        return "legacy"
    name = (pin or {}).get("ref") or (version.refs[0] if version.refs else "")
    return f"{name} · {version.commit[:7]}" if name else version.commit[:7]


def _excluded(link: LabPack) -> set[int]:
    """The ids of the instances left out of the pack of ``link``."""
    return {instance.pk for instance in link.excluded.all()}


def label(pack: Pack, version: PackVersion, pin: dict | None = None) -> str:
    """Name a pack at its version for the pages and the logs: ``demo_vpn @ v1.2 (a1b2c3d)``."""
    if version.is_legacy:
        return pack.name
    name = (pin or {}).get("ref") or (version.refs[0] if version.refs else "")
    return (
        f"{pack.name} @ {name} ({version.commit[:7]})" if name else f"{pack.name} @ {version.short}"
    )


def link_of(lab: Lab, pack: Pack) -> LabPack:
    """The ``LabPack`` of ``pack`` in ``lab``; ``PacksRefused`` when the lab does not apply it."""
    link = LabPack.objects.filter(lab=lab, pack=pack).select_related("pack", "pack__source").first()
    if link is None:
        raise PacksRefused(f"{lab.name} does not apply {pack.name}: add it first.")
    return link


def pinned(lab: Lab, pack: Pack) -> dict | None:
    """The pin of ``pack`` on ``lab`` (``{"ref", "commit"}``), None when not pinned or absent."""
    link = LabPack.objects.filter(lab=lab, pack=pack).first()
    return link.pin if link else None


def pin(lab: Lab, pack: Pack, ref: str = "") -> PackVersion:
    """Pin ``pack`` on ``lab`` at ``ref`` (the default branch when empty): read it from its
    repository when needed. ``GitError`` / ``PackRefused`` / ``PacksRefused`` say why not;
    nothing changes then."""
    if pack.source_id is None:
        raise PacksRefused(f"{pack.name} has no Git source: it has one version.")
    link = link_of(lab, pack)
    version = pack_git.read_version(pack, ref)
    link.ref = (ref or pack.source.default_ref).strip()
    link.commit = version.commit
    link.save(update_fields=["ref", "commit"])
    return version


def ensure_pinned(lab: Lab, stack: Stack | None = None) -> None:
    """Pin the packs of ``lab`` that come from Git and have no pin, at their default branch
    (the first provisioning): from then on the lab applies that commit. ``stack``: a pack not
    written for it (the instance being provisioned) that cannot be read does not block it: it
    stays unpinned, the next run tries again."""
    for link in links(lab):
        if link.pack.source_id is None or link.commit:
            continue
        try:
            pin(lab, link.pack)
        except GitError, pack_git.PackRefused, PacksRefused:
            # ``for_stacks`` may be behind the branch: try every pack, but only one written for
            # this stack refuses the run.
            if stack is None or link.pack.for_stacks.filter(pk=stack.pk).exists():
                raise


def receivers(
    lab: Lab, version: PackVersion | None, excluded: set[int] | None = None
) -> tuple[list[LabStack], list[str]]:
    """The instances of ``lab`` that ``version`` reaches (``excluded``: ids left out), and the
    names of the stacks it has a section for that the lab has no instance of (that section is
    not used)."""
    if version is None:
        return [], []
    excluded = excluded or set()
    instances = list(lab.stacks.select_related("stack").order_by("name"))
    reached = [
        instance
        for instance in instances
        if version.has_section(instance.stack) and instance.pk not in excluded
    ]
    present = {instance.stack.slug for instance in instances}
    unused = sorted(set(version.all_sections) - present)
    names = dict(Stack.objects.filter(slug__in=unused).values_list("slug", "name"))
    return reached, [names.get(slug, slug) for slug in unused]


def version_rows(lab: Lab) -> list[dict]:
    """Describe each pack of ``lab`` for the pages: its version, what it holds, the instances
    it reaches, one ``cells`` entry per instance of the lab (the matrix of the Packs tab: has a
    section, receives it, its steps and where they land), the versions to choose from (the last
    fetch of its repository, no network) and whether the branch it follows has moved."""
    rows = []
    instances = list(lab.stacks.select_related("stack").order_by("name"))
    next_step = {instance.pk: len(instance.stack.steps or []) + 1 for instance in instances}
    for link in links(lab):
        pack, version = link.pack, version_or_none(link)
        excluded = _excluded(link)
        reached, unused = receivers(lab, version, excluded)
        cells = []
        for instance in instances:
            section = version is not None and version.has_section(instance.stack)
            on = section and instance.pk not in excluded
            count = len(version.steps_for(instance.stack)) if section else 0
            start = next_step[instance.pk]
            if on:
                next_step[instance.pk] += count
            cells.append(
                {
                    "instance": instance,
                    "section": section,
                    "on": on,
                    "steps": count,
                    "start": start,
                    "end": start + count - 1,
                }
            )
        row = {
            "link": link,
            "pack": pack,
            "version": version,
            "pin": link.pin,
            "label": label(pack, version, link.pin) if version else pack.name,
            "version_label": _version_label(version, link.pin),
            "files": len(version.files.all()) if version else 0,
            "steps": version.step_count if version else 0,
            "reached": [
                {"instance": instance, "steps": len(version.steps_for(instance.stack))}
                for instance in reached
            ],
            "unused": unused,
            "cells": cells,
            "git": pack.source_id is not None,
            "unread": version is None,
            "tags": [],
            "branches": [],
            "moved": False,
        }
        if pack.source_id is not None:
            refs = pack.source.refs or {}
            row["tags"], row["branches"] = pack_git.ref_names(pack.source)
            now = (refs.get("branches") or {}).get(link.ref)
            row["moved"] = bool(link.commit and now and now != link.commit)
        rows.append(row)
    return rows


def instance_rows(instance: LabStack) -> list[dict]:
    """What ``instance`` receives from the packs of its lab, for its panel: the label of each
    pack at its version and the number of steps of its section."""
    return [
        {
            "pack": pack,
            "label": label(pack, version, pinned(instance.lab, pack)),
            "steps": len(version.steps_for(instance.stack)),
        }
        for pack, version in applied(instance)
    ]


def check_packs(
    lab: Lab, packs: list[Pack], excluded: dict[int, set[int]] | None = None
) -> list[str]:
    """Return the problems of applying ``packs`` to ``lab``: for each instance, the steps of its
    stack, then the section of its stack of each pack that reaches it, checked with the members,
    secrets and settings of the instance and the files of those packs. ``excluded``: by pack id,
    the ids of the instances left out (default: as stored)."""
    current = {link.pack_id: link for link in links(lab)}
    if excluded is None:
        excluded = {pk: _excluded(link) for pk, link in current.items()}
    versions = {
        pack.pk: version_or_none(current.get(pack.pk) or LabPack(lab=lab, pack=pack))
        for pack in packs
    }
    problems = []
    for instance in lab.stacks.select_related("stack").order_by("name"):
        stack = instance.stack
        reaching = [
            (pack, versions[pack.pk])
            for pack in packs
            if versions[pack.pk] is not None
            and versions[pack.pk].has_section(stack)
            and instance.pk not in excluded.get(pack.pk, set())
        ]
        context = StepsContext(
            members=set(instance.member_keys) or {m["key"] for m in stack.members},
            secrets=set(instance.secret_names or stack.secrets),
            files={file.name for _, version in reaching for file in version.files.all()},
            settings={s["name"] for s in stack.instance_settings or []},
        )
        lines = [f"steps of the stack: {line}" for line in validate_steps(stack.steps, context)]
        for pack, version in reaching:
            lines += [
                f"pack {pack.name}: {line}"
                for line in validate_steps(version.steps_for(stack), context)
            ]
        problems += [f"{instance.name}, {line}" for line in lines]
    return problems


def _locked(lab: Lab) -> None:
    """Hold the row of ``lab`` until the transaction ends: two changes of its packs at once
    run one after the other (one never drops the pack the other added)."""
    Lab.objects.select_for_update().filter(pk=lab.pk).first()


def set_packs(lab: Lab, pack_ids: list[int]) -> None:
    """Make ``lab`` apply ``pack_ids`` in that order. A pack kept keeps its pin.

    Unknown ids are refused; a repeated id counts once. A change that makes the steps of an
    instance fail a check they passed before is refused (``PacksRefused`` names the instance,
    the pack and the step; nothing is saved); a problem already there does not block it.
    """
    with transaction.atomic():
        _locked(lab)
        _set(lab, pack_ids)


def _set(lab: Lab, pack_ids: list[int]) -> None:
    ordered = list(dict.fromkeys(pack_ids))
    found = {p.pk: p for p in Pack.objects.filter(pk__in=ordered)}
    missing = [pk for pk in ordered if pk not in found]
    if missing:
        raise PacksRefused(f"No pack with the id {missing[0]}.")
    before = set(check_packs(lab, lab_packs(lab)))
    problems = [
        line for line in check_packs(lab, [found[pk] for pk in ordered]) if line not in before
    ]
    if problems:
        raise PacksRefused(" ".join(problems))
    LabPack.objects.filter(lab=lab).exclude(pack_id__in=ordered).delete()
    for position, pk in enumerate(ordered):
        LabPack.objects.update_or_create(lab=lab, pack_id=pk, defaults={"position": position})


def add_pack(lab: Lab, pack: Pack) -> None:
    """Append ``pack`` to the packs of ``lab``."""
    with transaction.atomic():
        _locked(lab)
        current = [p.pk for p in lab_packs(lab)]
        if pack.pk not in current:
            _set(lab, [*current, pack.pk])


def remove_pack(lab: Lab, pack: Pack) -> None:
    """Take ``pack`` off the packs of ``lab``; ``PacksRefused`` when the lab does not apply it."""
    with transaction.atomic():
        _locked(lab)
        current = [p.pk for p in lab_packs(lab)]
        if pack.pk not in current:
            raise PacksRefused(f"{lab.name} does not apply {pack.name}.")
        _set(lab, [pk for pk in current if pk != pack.pk])


def set_receives(lab: Lab, pack: Pack, instance: LabStack, receives: bool) -> None:
    """Make ``instance`` receive ``pack`` again, or leave it out (two Collectors, one per site).

    ``PacksRefused`` when the lab does not apply the pack, when the instance has no section in
    it, or when receiving it makes the steps of the instance fail a check (nothing changes)."""
    with transaction.atomic():
        _locked(lab)
        link = link_of(lab, pack)
        version = version_or_none(link)
        if receives and version is not None and not version.has_section(instance.stack):
            raise PacksRefused(f"{pack.name} has no section for {instance.stack.name}.")
        if not receives:
            link.excluded.add(instance)
            return
        packs = lab_packs(lab)
        before = set(check_packs(lab, packs))
        excluded = {other.pack_id: _excluded(other) for other in links(lab)}
        excluded[pack.pk] = excluded.get(pack.pk, set()) - {instance.pk}
        problems = [line for line in check_packs(lab, packs, excluded) if line not in before]
        if problems:
            raise PacksRefused(" ".join(problems))
        link.excluded.remove(instance)


def move_pack(lab: Lab, pack: Pack, delta: int) -> None:
    """Move ``pack`` ``delta`` places in the order of ``lab`` (-1: runs one place earlier). The
    checks do not depend on the order: nothing is checked again."""
    with transaction.atomic():
        _locked(lab)
        ordered = [link.pack_id for link in links(lab)]
        if pack.pk not in ordered:
            raise PacksRefused(f"{lab.name} does not apply {pack.name}: add it first.")
        index = ordered.index(pack.pk)
        target = max(0, min(len(ordered) - 1, index + delta))
        ordered.insert(target, ordered.pop(index))
        for position, pk in enumerate(ordered):
            LabPack.objects.filter(lab=lab, pack_id=pk).update(position=position)


def copy_packs(source: Lab, lab: Lab) -> None:
    """Make ``lab`` apply the packs of ``source``, in the same order and at the same pins, with
    the same instances left out (by name; the Duplicate of a lab)."""
    with transaction.atomic():
        LabPack.objects.filter(lab=lab).delete()
        by_name = {instance.name: instance for instance in lab.stacks.all()}
        for link in links(source):
            copy = LabPack.objects.create(
                lab=lab,
                pack_id=link.pack_id,
                position=link.position,
                ref=link.ref,
                commit=link.commit,
            )
            left_out = [by_name[i.name] for i in link.excluded.all() if i.name in by_name]
            if left_out:
                copy.excluded.add(*left_out)
