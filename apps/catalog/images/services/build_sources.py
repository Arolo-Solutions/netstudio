"""Build sources: scan a vrnetlab repository for its recipes, export it at a commit.

Git runs on the NetStudio side only, through ``apps.gitsync.services.run.run_git``
(credentials in temporary 0600 files or ``GIT_ASKPASS``, never on the command line nor in a
log; the server key kept at the first SSH connection, ``checked_host``). Each source keeps a
bare cache repository under ``GIT_WORKDIR/build-sources/<pk>.git``:

- ``scan_source``: a shallow fetch of the ref, its commit, the recipe folders of the tree at
  that commit (``recipes.find_recipes``); the commit is kept under ``refs/netstudio/<sha>`` so a
  build can export it after the branch moved.
- ``list_refs``: the branches and tags of the repository (``git ls-remote``), for the list
  of the "Branch or tag" field, kept ``REFS_CACHE_SECONDS`` per source.
- ``export_recipes``: ``git archive --format=tar <commit>`` of the whole repository (a few MB:
  the recipe Makefiles include files at the top and in ``common/``), written where the daemon
  downloads it from. A commit the cache lost (volume emptied) is fetched again by its sha.
"""

import fcntl
import logging
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.catalog.images.services.recipes import MakefileHints, find_recipes, parse_makefile
from apps.catalog.models import BuildSource
from apps.core import events
from apps.gitsync.services.connection import checked_host
from apps.gitsync.services.errors import GitError
from apps.gitsync.services.keys import new_key_pair
from apps.gitsync.services.run import run_git

logger = logging.getLogger(__name__)

#: Default source of the form: the upstream vrnetlab project, public, on its default branch.
DEFAULT_NAME = "vrnetlab"
DEFAULT_URL = "https://github.com/srl-labs/vrnetlab.git"
DEFAULT_REF = "master"
#: How long the branches and tags of a source are kept (the field asks at each edit).
REFS_CACHE_SECONDS = 300
#: Most branches, and tags, offered.
MAX_REFS = 500


def cache_dir(source: BuildSource) -> Path:
    """The bare cache repository of ``source``."""
    return Path(settings.GIT_WORKDIR) / "build-sources" / f"{source.pk}.git"


@contextmanager
def _locked(source: BuildSource) -> Iterator[None]:
    """Serialise the git calls on the cache repository of ``source`` (scan, export, diff):
    two Celery workers never fetch into the same repository at once."""
    lock = cache_dir(source).with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _cache(source: BuildSource) -> Path:
    """Return the cache repository of ``source``, created empty when missing."""
    path = cache_dir(source)
    if not (path / "HEAD").is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        run_git(source, ["init", "--quiet", "--bare", str(path)])
    return path


def _fetch(source: BuildSource, cache: Path, what: str) -> str:
    """Fetch ``what`` (the ref, or a commit sha) at depth 1 and return its commit."""
    run_git(source, ["fetch", "--quiet", "--depth", "1", "--no-tags", source.url, what], cwd=cache)
    commit = run_git(source, ["rev-parse", "FETCH_HEAD^{commit}"], cwd=cache).stdout.strip()
    run_git(source, ["update-ref", f"refs/netstudio/{commit}", commit], cwd=cache)
    return commit


def _version_key(name: str) -> list:
    """Sort key of a tag by its numbers: v0.20.1 after v0.9.0 (newest first, reversed)."""
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", name)
    ]


def list_refs(source: BuildSource, *, fresh: bool = False) -> tuple[list[str], list[str]]:
    """Return the branches and the tags of ``source``, sorted (``git ls-remote``, no fetch).

    Kept ``REFS_CACHE_SECONDS`` per source and URL; ``fresh`` asks the server again. Raises
    ``GitError`` when the repository cannot be read (credentials, unknown server key...).
    """
    key = f"build-source-refs:{source.pk}:{source.url}"
    if not fresh and (kept := cache.get(key)) is not None:
        return kept
    with checked_host(source):
        out = run_git(source, ["ls-remote", "--heads", "--tags", source.url]).stdout
    branches, tags = set(), set()
    for line in out.splitlines():
        _, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            branches.add(ref.removeprefix("refs/heads/"))
        elif ref.startswith("refs/tags/"):
            tags.add(ref.removeprefix("refs/tags/").removesuffix("^{}"))
    refs = (sorted(branches)[:MAX_REFS], sorted(tags, key=_version_key, reverse=True)[:MAX_REFS])
    cache.set(key, refs, REFS_CACHE_SECONDS)
    return refs


def makefile_hints(source: BuildSource, recipe: str) -> MakefileHints:
    """What the ``Makefile`` of ``recipe`` says at the scanned commit (``git show`` in the cache
    repository, read as text). Empty hints when the source is not scanned, the cache is gone or
    the file cannot be read: the dialog then proposes nothing from it."""
    if not source.commit or recipe not in (source.recipes or []):
        return MakefileHints()
    key = f"build-source-makefile:{source.pk}:{source.commit}:{recipe}"
    if (kept := cache.get(key)) is not None:
        return kept
    path = cache_dir(source)
    if not (path / "HEAD").is_file():
        return MakefileHints()
    try:
        text = run_git(source, ["show", f"{source.commit}:{recipe}/Makefile"], cwd=path).stdout
    except GitError:
        return MakefileHints()
    hints = parse_makefile(text)
    cache.set(key, hints, REFS_CACHE_SECONDS)
    return hints


def scan_source(source: BuildSource) -> list[str]:
    """Fetch the ref of ``source``, list its recipes and save them with the commit.

    Raise ``GitError`` (message safe to show) when the repository cannot be read; the error is
    saved on the source too.
    """
    try:
        with checked_host(source), _locked(source):
            cache = _cache(source)
            commit = _fetch(source, cache, source.ref)
            tree = run_git(source, ["ls-tree", "-r", "--name-only", commit], cwd=cache).stdout
    except GitError as exc:
        source.last_error = str(exc)
        source.save(update_fields=["last_error", "updated_at"])
        logger.warning("Build source %s: scan failed: %s", source.pk, exc)
        raise
    source.commit = commit
    source.recipes = find_recipes(tree.splitlines())
    source.scanned_at = timezone.now()
    source.last_error = ""
    source.save(update_fields=["commit", "recipes", "scanned_at", "last_error", "updated_at"])
    logger.info(
        "Build source %s scanned at %s: %d recipes", source.pk, commit[:10], len(source.recipes)
    )
    return source.recipes


def export_recipes(source: BuildSource, commit: str, destination: Path) -> int:
    """Write ``git archive`` of ``commit`` to ``destination``; return its size in bytes."""
    with checked_host(source), _locked(source):
        cache = _cache(source)
        known = run_git(source, ["cat-file", "-e", f"{commit}^{{commit}}"], cwd=cache, check=False)
        if known.returncode != 0:
            logger.info("Build source %s: commit %s not cached, fetching it", source.pk, commit)
            if _fetch(source, cache, commit) != commit:
                raise GitError(f"The repository gave another commit than {commit[:10]}.")
        archive = run_git(source, ["archive", "--format=tar", commit], cwd=cache, text=False).stdout
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(archive)
    return len(archive)


#: Most lines of ``changes_since``.
MAX_CHANGE_LINES = 40


def changes_since(source: BuildSource, previous: str) -> list[str]:
    """``git diff --stat`` of the recipe repository from ``previous`` to the scanned commit.

    Shown in the build dialog, so that an administrator sees what changed in the code that
    runs as root on the build host since the last build of the source. Empty when there is
    nothing to compare; one line saying why when the diff cannot be read (commit not cached).
    """
    if not previous or not source.commit or previous == source.commit:
        return []
    cache = cache_dir(source)
    if not (cache / "HEAD").is_file():
        return ["(the cache of this source is empty: scan it to see the changes)"]
    try:
        with _locked(source):
            result = run_git(
                source,
                ["diff", "--stat=100", f"{previous}..{source.commit}"],
                cwd=cache,
                check=False,
            )
    except GitError as exc:
        return [f"(changes not readable: {exc})"]
    if result.returncode != 0:
        return [f"(changes since {previous[:10]} not readable: that commit is not cached)"]
    lines = [line.rstrip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) > MAX_CHANGE_LINES:
        lines = [*lines[: MAX_CHANGE_LINES - 1], f"... {len(lines) - MAX_CHANGE_LINES + 1} more"]
    return lines


def generate_ssh_key(source: BuildSource) -> str:
    """Give ``source`` a new SSH key pair (replacing any previous one); return the public key."""
    private, public = new_key_pair(f"netstudio-build-source-{source.pk}")
    source.set_secret(private)
    source.ssh_public_key = public
    source.save(update_fields=["secret_encrypted", "ssh_public_key", "updated_at"])
    return public


def delete_source(source: BuildSource) -> None:
    """Delete ``source`` and its cache repository (builds keep their URL and commit)."""
    path = cache_dir(source)
    source.delete()
    events.record("source.deleted", f"Build source {source.name}")
    shutil.rmtree(path, ignore_errors=True)
