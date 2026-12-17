"""Read packs from their own Git repository (packs in Git, phase 2).

Git runs on the NetStudio side only through ``apps.gitsync.services.run.run_git``
(credentials in temporary files, the server key kept at the first SSH connection,
``checked_host``). Each source keeps a bare cache repository under
``GIT_WORKDIR/pack-sources/<pk>.git``; a commit is fetched once (depth 1) and kept under
``refs/netstudio/<sha>``.

A pack is one folder of the repository:

    <folder>/pack.json          {"name", "description", "stacks": {"<stack>": {"steps"}}}
    <folder>/files/<name>       its files, as they are, shared by the sections

One pack is one demo: ``stacks`` holds one section of steps per stack of the Node
catalog it sets up. The old layout (``stacks`` a list of stack names and one ``steps``) is still
read: the same steps for each stack it lists.

``read_version`` turns a branch, a tag or a commit of that folder into a ``PackVersion``: the
content of a commit never changes, so it is read, checked (``validate_steps``, file names and
sizes) and saved once. A commit that does not check is refused as a whole, with the reason.
"""

import fcntl
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.catalog.models import Pack, PackFile, PackSource, PackVersion, Stack
from apps.catalog.models.pack import MAX_FILE_SIZE, validate_file_name
from apps.catalog.services.provision_steps import TEMPLATE, StepsContext, validate_steps
from apps.core import events
from apps.gitsync.services.connection import checked_host
from apps.gitsync.services.errors import GitError
from apps.gitsync.services.fetch import read_blobs
from apps.gitsync.services.run import run_git

logger = logging.getLogger(__name__)

PACK_JSON = "pack.json"
FILES = "files/"
SHA = re.compile(r"^[0-9a-f]{40}\Z")
#: A commit written short, as NetStudio shows it ("4c0b353"): 7 hex digits at least.
SHORT_SHA = re.compile(r"^[0-9a-f]{7,39}\Z")
#: Most branches, and tags, kept per source.
MAX_REFS = 500


class PackRefused(GitError):
    """A pack read from the repository is refused as a whole; the message says why."""


def cache_dir(source: PackSource) -> Path:
    """The bare cache repository of ``source``."""
    return Path(settings.GIT_WORKDIR) / "pack-sources" / f"{source.pk}.git"


@contextmanager
def _locked(source: PackSource) -> Iterator[None]:
    """Serialise the git calls on the cache repository (two workers never fetch at once)."""
    lock = cache_dir(source).with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _cache(source: PackSource) -> Path:
    """Return the cache repository of ``source``, created empty when missing."""
    path = cache_dir(source)
    if not (path / "HEAD").is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        run_git(source, ["init", "--quiet", "--bare", str(path)])
    return path


def _remember(source: PackSource, error: str) -> None:
    """Keep why the last read failed, shown on the source."""
    source.last_error = error
    source.save(update_fields=["last_error", "updated_at"])


def list_refs(source: PackSource) -> dict[str, dict[str, str]]:
    """Ask the server for its branches and tags (``git ls-remote``), keep and return them.

    ``{"branches": {name: sha}, "tags": {name: sha}}``; an annotated tag gives the commit it
    points to. ``GitError`` says why when the repository cannot be read.
    """
    try:
        with checked_host(source):
            out = run_git(source, ["ls-remote", "--heads", "--tags", source.url]).stdout
    except GitError as exc:
        _remember(source, str(exc))
        raise
    branches: dict[str, str] = {}
    tags: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            branches[ref.removeprefix("refs/heads/")] = sha
        elif ref.startswith("refs/tags/"):
            name = ref.removeprefix("refs/tags/")
            if name.endswith("^{}"):  # the commit of an annotated tag wins over the tag object
                tags[name.removesuffix("^{}")] = sha
            else:
                tags.setdefault(name, sha)
    source.refs = {
        "branches": dict(sorted(branches.items())[:MAX_REFS]),
        "tags": dict(
            sorted(tags.items(), key=lambda kv: _version_key(kv[0]), reverse=True)[:MAX_REFS]
        ),
    }
    source.fetched_at = timezone.now()
    source.last_error = ""
    source.save(update_fields=["refs", "fetched_at", "last_error", "updated_at"])
    return source.refs


def _version_key(name: str) -> list:
    """Sort key of a tag by its numbers: v0.20.1 after v0.9.0."""
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", name)
    ]


def ref_names(source: PackSource) -> tuple[list[str], list[str]]:
    """Return the tags (newest number first) and the branches (alphabetical) of the last fetch.

    The refs are kept in a JSON column, which does not keep the order of the keys: sorted here.
    """
    refs = source.refs or {}
    tags = sorted(refs.get("tags") or {}, key=_version_key, reverse=True)
    return tags, sorted(refs.get("branches") or {})


def resolve(source: PackSource, ref: str, *, fresh: bool = True) -> tuple[str, str]:
    """Return ``(commit, kind)`` of ``ref``: a commit sha (40 hex, or 7 and more: the full one is
    looked for), a tag or a branch name.

    ``kind`` is ``commit``, ``tag`` or ``branch``; a tag wins over a branch of the same name.
    ``fresh`` asks the server for its refs again (a branch moves), else the last fetch is used.
    """
    ref = (ref or source.default_ref).strip()
    if SHA.match(ref):
        return ref, "commit"
    refs = list_refs(source) if fresh or not source.refs else source.refs
    if ref in refs["tags"]:
        return refs["tags"][ref], "tag"
    if ref in refs["branches"]:
        return refs["branches"][ref], "branch"
    if SHORT_SHA.match(ref):
        return _expand(source, ref, refs), "commit"
    raise GitError(f"The repository has no branch, tag or commit called {ref}.")


def _expand(source: PackSource, short: str, refs: dict) -> str:
    """Return the full commit that ``short`` starts: among the branch and tag tips and the
    versions already read from ``source``, else in the history of its branches, read first."""
    known = {
        *refs["branches"].values(),
        *refs["tags"].values(),
        *PackVersion.objects.filter(pack__source=source).values_list("commit", flat=True),
    }
    found = {sha for sha in known if sha.startswith(short)}
    if len(found) > 1:
        raise GitError(f"{short} is the start of several commits: give more of it.")
    if found:
        return found.pop()
    with checked_host(source), _locked(source):
        cache = _cache(source)
        run_git(
            source,
            [
                "fetch",
                "--quiet",
                "--filter=blob:none",
                "--no-tags",
                source.url,
                "+refs/heads/*:refs/netstudio-branches/*",
            ],
            cwd=cache,
        )
        parsed = run_git(
            source,
            ["rev-parse", "--verify", "--quiet", f"{short}^{{commit}}"],
            cwd=cache,
            check=False,
        )
    commit = parsed.stdout.strip()
    if parsed.returncode != 0 or not SHA.match(commit):
        raise GitError(
            f"The repository has no branch, tag or commit called {short} "
            "(a short commit is looked for in the history of the branches)."
        )
    return commit


def names_of(source: PackSource, commit: str) -> list[str]:
    """The tags then the branches of the last fetch that point to ``commit``."""
    refs = source.refs or {}
    return [n for n, sha in (refs.get("tags") or {}).items() if sha == commit] + [
        n for n, sha in (refs.get("branches") or {}).items() if sha == commit
    ]


def _fetch(source: PackSource, cache: Path, commit: str, kind: str, ref: str) -> None:
    """Make ``commit`` available in the cache (depth 1), unless it is already there."""
    have = run_git(source, ["cat-file", "-e", f"{commit}^{{commit}}"], cwd=cache, check=False)
    if have.returncode == 0:
        return
    what = {"tag": f"refs/tags/{ref}", "branch": f"refs/heads/{ref}"}.get(kind, commit)
    run_git(source, ["fetch", "--quiet", "--depth", "1", "--no-tags", source.url, what], cwd=cache)
    fetched = run_git(source, ["rev-parse", "FETCH_HEAD^{commit}"], cwd=cache).stdout.strip()
    if fetched != commit:  # the branch moved between the listing and the fetch
        raise GitError(f"{ref} moved while it was read: try again.")
    run_git(source, ["update-ref", f"refs/netstudio/{commit}", commit], cwd=cache)


def _tree(source: PackSource, cache: Path, commit: str) -> dict[str, str]:
    """Return ``{path: blob id}`` of every file of the repository at ``commit``."""
    listing = run_git(source, ["ls-tree", "-r", "-z", "--full-tree", commit], cwd=cache).stdout
    blobs: dict[str, str] = {}
    for entry in listing.split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind == "blob" and mode != "120000":
            blobs[name] = sha
    return blobs


def _prefix(folder: str) -> str:
    return f"{folder.strip('/')}/" if folder.strip("/") else ""


def discover(source: PackSource, ref: str = "") -> list[str]:
    """Return the folders of the repository that hold a ``pack.json`` at ``ref`` (the default
    branch when empty), sorted; the root is ``""``."""
    try:
        commit, kind = resolve(source, ref)
        with checked_host(source), _locked(source):
            cache = _cache(source)
            _fetch(source, cache, commit, kind, ref or source.default_ref)
            paths = _tree(source, cache, commit)
    except GitError as exc:
        _remember(source, str(exc))
        raise
    folders = {
        path[: -len(PACK_JSON)].rstrip("/") for path in paths if path.split("/")[-1] == PACK_JSON
    }
    return sorted(folders)


@dataclass
class ParsedPack:
    """A pack read from the repository, checked."""

    name: str
    description: str
    sections: dict[str, list] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    #: The sections of node templates: ``{template slug: {"api": {...}, "steps": [...]}}``.
    templates: dict[str, dict] = field(default_factory=dict)

    @property
    def stacks(self) -> list[str]:
        """The slugs of the stacks the pack has a section for, in the order of the file."""
        return list(self.sections)


#: What ``stacks`` must look like, for the refusals.
_STACKS_SHAPE = (
    "stacks is an object with one section per stack, at least one:"
    ' {"<stack name>": {"steps": [...]}}.'
)


_TEMPLATES_SHAPE = (
    'templates is an object with one section per node template: {"<template slug>":'
    ' {"api": {"url": "https://${node:mgmt_ip}", "insecure_tls": true}, "steps": [...]}}.'
)


def _templates(where: str, meta: dict) -> dict[str, dict]:
    """Return the sections of node templates of ``meta``; ``PackRefused`` says what is wrong.

    Each section runs against every node of its template, once the node is up (firewall
    provisioning): ``api`` is the address of the node (``url``, ``insecure_tls``), ``steps`` are
    checked as a template section (``cli``, ``${node:<field>}``).
    """
    templates = meta.get("templates")
    if templates is None:
        return {}
    if not isinstance(templates, dict):
        raise PackRefused(f"{where}: {_TEMPLATES_SHAPE}")
    sections: dict[str, dict] = {}
    for slug, section in templates.items():
        key = f"templates.{slug}"
        if not isinstance(slug, str) or not slug.strip() or not isinstance(section, dict):
            raise PackRefused(f"{where}: {_TEMPLATES_SHAPE}")
        extra = sorted(set(section) - {"api", "steps"})
        if extra:
            raise PackRefused(f"{where}: {key} has an unknown key: {', '.join(extra)}.")
        api = section.get("api")
        if not (
            isinstance(api, dict)
            and set(api) <= {"url", "insecure_tls"}
            and isinstance(api.get("url"), str)
            and api["url"].strip()
        ):
            raise PackRefused(f'{where}: {key}.api is {{"url": "https://${{node:mgmt_ip}}"}}.')
        if not isinstance(api.get("insecure_tls", False), bool):
            raise PackRefused(f"{where}: {key}.api.insecure_tls is true or false.")
        steps = section.get("steps", [])
        if not isinstance(steps, list):
            raise PackRefused(f"{where}: {key}.steps is a list of steps.")
        problems = validate_steps(steps, StepsContext(section=TEMPLATE))
        if problems:
            raise PackRefused(f"{where}: {key}: {' '.join(problems)}")
        sections[slug.strip()] = {"api": dict(api), "steps": steps}
    return sections


def _sections(where: str, meta: dict) -> dict[str, list]:
    """Return the steps by stack slug of ``meta``; ``PackRefused`` says what is wrong.

    The old layout (``stacks`` a list of names, one ``steps``) gives the same steps to each stack.
    A pack with node template sections (``templates``) may have no ``stacks``.
    """
    stacks = meta.get("stacks")
    if stacks is None and meta.get("templates"):
        return {}
    if isinstance(stacks, list):
        if not stacks or not all(isinstance(slug, str) and slug.strip() for slug in stacks):
            raise PackRefused(f"{where}: {_STACKS_SHAPE}")
        steps = meta.get("steps", [])
        problems = validate_steps(steps)
        if problems:
            raise PackRefused(f"{where}: {' '.join(problems)}")
        return {slug.strip(): list(steps) for slug in stacks}
    if not isinstance(stacks, dict) or not stacks:
        raise PackRefused(f"{where}: {_STACKS_SHAPE}")
    if "steps" in meta:
        raise PackRefused(
            f"{where}: steps goes inside the section of each stack, not beside stacks."
        )
    sections: dict[str, list] = {}
    for slug, section in stacks.items():
        key = f"stacks.{slug}"
        if not slug.strip():
            raise PackRefused(f"{where}: {_STACKS_SHAPE}")
        if not isinstance(section, dict):
            raise PackRefused(f'{where}: {key} is an object with steps: {{"steps": [...]}}.')
        extra = sorted(set(section) - {"steps"})
        if extra:
            raise PackRefused(f"{where}: {key} has an unknown key: {', '.join(extra)}.")
        steps = section.get("steps", [])
        if not isinstance(steps, list):
            raise PackRefused(f"{where}: {key}.steps is a list of steps.")
        problems = validate_steps(steps)
        if problems:
            raise PackRefused(f"{where}: {key}: {' '.join(problems)}")
        sections[slug.strip()] = steps
    return sections


def _check_templates(where: str, parsed: ParsedPack) -> None:
    """An unknown template slug in ``templates`` refuses the pack."""
    from apps.catalog.models import Template

    known = set(Template.objects.filter(slug__in=parsed.templates).values_list("slug", flat=True))
    unknown = sorted(set(parsed.templates) - known)
    if unknown:
        raise PackRefused(
            f"{where}/{PACK_JSON}: no template called {', '.join(unknown)} on the Templates page."
        )


def _stacks_of(where: str, parsed: ParsedPack) -> list[Stack]:
    """The stacks that ``parsed`` has a section for; an unknown one refuses it."""
    found = list(Stack.objects.filter(slug__in=parsed.stacks))
    unknown = sorted(set(parsed.stacks) - {stack.slug for stack in found})
    if unknown:
        raise PackRefused(
            f"{where}/{PACK_JSON}: no stack called {', '.join(unknown)} on the Templates page."
        )
    return found


def parse_pack(where: str, files: dict[str, bytes]) -> ParsedPack:
    """Check the files of a pack folder (paths relative to it); ``PackRefused`` says why not."""
    raw = files.get(PACK_JSON)
    if raw is None:
        raise PackRefused(f"{where}: there is no {PACK_JSON}.")
    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackRefused(f"{where}{PACK_JSON}: not valid JSON ({exc}).") from None
    if not isinstance(meta, dict):
        raise PackRefused(f"{where}{PACK_JSON}: it is an object with name, description, steps.")
    name, description = meta.get("name"), meta.get("description", "")
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise PackRefused(f"{where}{PACK_JSON}: name is a text of 1 to 100 characters.")
    if not isinstance(description, str) or len(description) > 300:
        raise PackRefused(f"{where}{PACK_JSON}: description is a text of up to 300 characters.")
    templates = _templates(f"{where}{PACK_JSON}", meta)
    sections = _sections(f"{where}{PACK_JSON}", meta)
    parsed = ParsedPack(name.strip(), description, sections, templates=templates)
    for path, data in files.items():
        if not path.startswith(FILES):
            continue
        file_name = path[len(FILES) :]
        try:
            validate_file_name(file_name)
        except ValidationError:
            raise PackRefused(f"{where}{path}: this file name is not allowed.") from None
        if len(data) > MAX_FILE_SIZE:
            raise PackRefused(f"{where}{path}: a pack file is at most 10 MB.")
        parsed.files[file_name] = data
    return parsed


def read_folder(source: PackSource, folder: str, ref: str = "") -> tuple[str, ParsedPack]:
    """Fetch ``ref`` and read the pack in ``folder``; return its commit and the checked pack."""
    commit, kind = resolve(source, ref)
    with checked_host(source), _locked(source):
        cache = _cache(source)
        _fetch(source, cache, commit, kind, ref or source.default_ref)
        prefix = _prefix(folder)
        blobs = {
            p[len(prefix) :]: s
            for p, s in _tree(source, cache, commit).items()
            if p.startswith(prefix)
        }
        wanted = {p: s for p, s in blobs.items() if p == PACK_JSON or p.startswith(FILES)}
        contents = read_blobs(source, cache, sorted(set(wanted.values())))
    where = f"{prefix or '/'}"
    where = where if where.endswith("/") else where + "/"
    return commit, parse_pack(where, {p: contents[s] for p, s in wanted.items()})


def read_version(pack: Pack, ref: str = "") -> PackVersion:
    """Return the ``PackVersion`` of ``pack`` at ``ref`` (default branch when empty), read from
    its repository when it is new. ``GitError`` / ``PackRefused`` say why not; nothing is saved."""
    source = pack.source
    if source is None:
        raise GitError(f"The pack {pack.name} has no Git source.")
    try:
        commit, _ = resolve(source, ref)
        existing = PackVersion.objects.filter(pack=pack, commit=commit).first()
        if existing is None:
            commit, parsed = read_folder(source, pack.folder, ref)
            stacks = _stacks_of(pack.folder or "/", parsed)
            _check_templates(pack.folder or "/", parsed)
            with transaction.atomic():
                existing = PackVersion.objects.create(
                    pack=pack,
                    commit=commit,
                    sections=parsed.sections,
                    template_sections=parsed.templates,
                )
                pack.for_stacks.add(*stacks)
                for name, data in parsed.files.items():
                    file = PackFile(pack=pack, version=existing, name=name)
                    file.set_content(data)
                    file.save()
            logger.info("Pack %s read at %s (%d files)", pack.slug, commit[:10], len(parsed.files))
    except GitError as exc:
        _remember(source, str(exc))
        raise
    names = names_of(source, commit)
    if names != existing.refs:
        existing.refs = names
        existing.save(update_fields=["refs"])
    return existing


def add_pack(source: PackSource, folder: str, ref: str = "") -> Pack:
    """Add the pack in ``folder`` of ``source`` to the catalog, read at ``ref``.

    The name, description come from ``pack.json``; a name or a slug another pack has is refused.
    """
    folder = folder.strip("/")
    if Pack.objects.filter(source=source, folder=folder).exists():
        raise PackRefused(f"The folder {folder or '/'} of {source.name} is already a pack.")
    try:
        _, parsed = read_folder(source, folder, ref)
    except GitError as exc:
        _remember(source, str(exc))
        raise
    found = _stacks_of(folder or "/", parsed)
    _check_templates(folder or "/", parsed)
    slug = slugify(parsed.name)[:100]
    if Pack.objects.filter(name=parsed.name).exists() or Pack.objects.filter(slug=slug).exists():
        raise PackRefused(f"A pack is already called {parsed.name}.")
    with transaction.atomic():
        pack = Pack.objects.create(
            name=parsed.name,
            slug=slug,
            description=parsed.description,
            source=source,
            folder=folder,
        )
        pack.for_stacks.set(found)
        events.record("pack.created", f"Pack {pack.name} from {source.name}")
    read_version(pack, ref)
    return pack
