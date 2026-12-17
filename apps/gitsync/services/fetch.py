"""Fetch of a linked repository and the Git state of its files.

``fetch`` runs ``git fetch origin <branch>`` in the working copy, then updates ``remote_head``,
``ahead`` (commits not pushed), ``behind`` (commits of the repository touching the lab folder
since the last pull) and rebuilds the ``GitFileState`` rows. Called by Celery beat every
10 min for linked labs and when the Configurations tab opens (at most once a minute per lab).
"""

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from apps.gitsync.models import GitFileState, GitRemote
from apps.gitsync.services.connection import checked_host
from apps.gitsync.services.errors import GitBusy, GitError
from apps.gitsync.services.run import GitCommandError, explain, run_git
from apps.gitsync.services.status import sha256, tree_digest
from apps.gitsync.services.workdir import ensure_workdir, locked

logger = logging.getLogger(__name__)

#: Folder of the configuration files, inside the lab folder.
CONFIGS = "configs/"
#: A fetch asked when the tab opens is skipped if the last one is more recent than this.
FETCH_INTERVAL = timedelta(minutes=1)


def rev_parse(remote: GitRemote, path: Path, ref: str) -> str:
    """Return the commit ``ref`` points at in the working copy, or ``""``."""
    result = run_git(
        remote, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=path, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def count(remote: GitRemote, path: Path, revisions: list[str], paths: Sequence[str] = ()) -> int:
    """Return the number of commits of ``rev-list <revisions> [-- paths]``."""
    args = ["rev-list", "--count", *revisions]
    if paths:
        args += ["--", *paths]
    return int(run_git(remote, args, cwd=path).stdout.strip() or 0)


def tree_files(remote: GitRemote, path: Path, commit: str) -> dict[str, bytes]:
    """Return the files under ``<folder>/configs/`` at ``commit``, relative to the folder.

    Blobs missing from the partial clone are fetched on demand by ``cat-file``.
    """
    if not commit:
        return {}
    prefix = remote.prefix
    listing = run_git(
        remote,
        ["ls-tree", "-r", "-z", "--full-tree", commit, "--", f"{prefix}{CONFIGS}"],
        cwd=path,
    ).stdout
    blobs: dict[str, str] = {}
    for entry in listing.split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind == "blob" and name.startswith(prefix) and mode != "120000":
            blobs[name[len(prefix) :]] = sha
    contents = read_blobs(remote, path, sorted(set(blobs.values())))
    return {name: contents[sha] for name, sha in blobs.items()}


def read_blobs(remote: GitRemote, path: Path, shas: list[str]) -> dict[str, bytes]:
    """Return the content of each blob of ``shas`` (``git cat-file --batch``)."""
    if not shas:
        return {}
    output = run_git(
        remote,
        ["cat-file", "--batch"],
        cwd=path,
        stdin="".join(f"{sha}\n" for sha in shas).encode(),
        text=False,
    ).stdout
    contents: dict[str, bytes] = {}
    position = 0
    for sha in shas:
        end = output.index(b"\n", position)
        header = output[position:end].decode().split()
        if len(header) != 3 or header[1] != "blob":
            raise GitError(f"Cannot read the file {sha[:7]} of the repository.")
        size = int(header[2])
        contents[sha] = output[end + 1 : end + 1 + size]
        position = end + 1 + size + 1
    return contents


def group_files(files: dict[str, bytes]) -> dict[str, tuple[str, str]]:
    """Group the files of ``configs/`` by node: ``{path: (node name or "", digest)}``.

    ``configs/<node>.cfg`` is the file of ``<node>``; ``configs/<node>/...`` its folder (one
    digest for the folder, ``status.tree_digest``). Any other file keeps its own path and no
    node name.
    """
    singles: dict[str, tuple[str, str]] = {}
    folders: dict[str, list[tuple[str, bytes]]] = {}
    for name, data in files.items():
        rest = name[len(CONFIGS) :]
        if "/" in rest:
            node, member = rest.split("/", 1)
            folders.setdefault(node, []).append((member, data))
        elif rest.endswith(".cfg") and len(rest) > 4:
            singles[name] = (rest[:-4], sha256(data))
        else:
            singles[name] = ("", sha256(data))
    for node, members in folders.items():
        singles[f"{CONFIGS}{node}/"] = (node, tree_digest(members))
    return singles


def rebuild_file_states(
    remote: GitRemote,
    base: dict[str, tuple[str, str]],
    local: dict[str, tuple[str, str]],
    theirs: dict[str, tuple[str, str]],
) -> None:
    """Replace the ``GitFileState`` rows of ``remote`` with the files of the three commits."""
    nodes = {node.name: node for node in remote.lab.nodes.with_configs().only("pk", "name")}
    rows = []
    for path in sorted(set(base) | set(local) | set(theirs)):
        name = next((side[path][0] for side in (local, theirs, base) if path in side), "")
        rows.append(
            GitFileState(
                remote=remote,
                node=nodes.get(name) if name else None,
                path=path,
                base_sha256=base.get(path, ("", ""))[1],
                local_sha256=local.get(path, ("", ""))[1],
                remote_sha256=theirs.get(path, ("", ""))[1],
            )
        )
    with transaction.atomic():
        GitFileState.objects.filter(remote=remote).delete()
        GitFileState.objects.bulk_create(rows)


@dataclass(frozen=True)
class RepoState:
    """Heads, counts and file digests of a working copy, read by ``read_state``."""

    remote_head: str
    ahead: int
    behind: int
    states: tuple[dict, dict, dict]


def read_state(remote: GitRemote, path: Path) -> RepoState:
    """Read the Git state of the working copy ``path`` (no network). Call it with the lock."""
    remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
    head = rev_parse(remote, path, "HEAD")
    base = rev_parse(remote, path, remote.base_head) if remote.base_head else ""
    ahead = 0
    if head:
        ahead = count(remote, path, [f"{remote_head}..{head}" if remote_head else head])
    behind = 0
    if remote_head:
        revisions = [f"{base}..{remote_head}" if base else remote_head]
        behind = count(remote, path, revisions, remote.pathspecs)
    states = tuple(
        group_files(tree_files(remote, path, commit)) for commit in (base, head, remote_head)
    )
    return RepoState(remote_head, ahead, behind, states)


def save_state(remote: GitRemote, state: RepoState, extra_fields: Iterable[str] = ()) -> None:
    """Store ``state`` on ``remote`` and its ``GitFileState`` rows; the fetch time is now.

    ``extra_fields`` are other fields of ``remote`` the caller changed, saved with them.
    """
    rebuild_file_states(remote, *state.states)
    remote.remote_head = state.remote_head
    remote.ahead = state.ahead
    remote.behind = state.behind
    remote.last_fetch_at = timezone.now()
    remote.last_error = ""
    remote.save(
        update_fields=[
            "remote_head",
            "ahead",
            "behind",
            "last_fetch_at",
            "last_error",
            "updated_at",
            *extra_fields,
        ]
    )


def fetch(remote: GitRemote) -> None:
    """Fetch the branch of ``remote`` and update its Git state; ``GitError`` says why not.

    A branch missing from the repository (the first push creates it) gives an empty remote.
    """
    try:
        with checked_host(remote), locked(remote):
            path = ensure_workdir(remote)
            fetch_branch(remote, path)
            state = read_state(remote, path)
    except GitBusy:
        raise
    except GitError as exc:
        remote.last_error = str(exc)
        remote.save(update_fields=["last_error", "updated_at"])
        raise
    save_state(remote, state)
    logger.info(
        "Git (lab %s): fetched %s, %s ahead, %s behind",
        remote.lab_id,
        state.remote_head[:7] or "no branch",
        state.ahead,
        state.behind,
    )


def fetch_branch(remote: GitRemote, path: Path) -> None:
    """Fetch the branch into ``origin/<branch>``; a missing branch removes that ref."""
    branch = remote.branch
    result = run_git(
        remote,
        [
            "fetch",
            "--quiet",
            "--no-tags",
            "origin",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        ],
        cwd=path,
        check=False,
    )
    if result.returncode == 0:
        return
    if "couldn't find remote ref" in result.stderr.lower():
        run_git(remote, ["update-ref", "-d", f"refs/remotes/origin/{branch}"], cwd=path)
        return
    raise GitCommandError(explain(result.stderr), result.stderr, result.returncode)


def fetch_if_stale(remote: GitRemote) -> bool:
    """Fetch unless the last fetch is less than a minute old. Return True when it fetched."""
    if remote.last_fetch_at and timezone.now() - remote.last_fetch_at < FETCH_INTERVAL:
        return False
    fetch(remote)
    return True
