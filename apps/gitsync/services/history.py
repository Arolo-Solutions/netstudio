"""Reading the working copy of a lab: commits, ancestry and node files.

Shared by commit, push and pull. ``open_workdir`` holds what every Git operation needs: the
server key checked, the lock of the working copy, the working copy itself.
"""

import io
import tarfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from apps.gitsync.models import GitRemote
from apps.gitsync.services.connection import checked_host
from apps.gitsync.services.fetch import CONFIGS, tree_files
from apps.gitsync.services.run import run_git
from apps.gitsync.services.status import sha256, tree_digest
from apps.gitsync.services.workdir import ensure_workdir, locked

#: Longest list of commits read for a dialog.
MAX_COMMITS = 50


@contextmanager
def open_workdir(remote: GitRemote) -> Iterator[Path]:
    """Yield the working copy of ``remote``: server key checked, lock held, cloned if missing."""
    with checked_host(remote), locked(remote):
        yield ensure_workdir(remote)


@dataclass(frozen=True)
class Commit:
    """One commit, as the push and pull dialogs list it."""

    sha: str
    author: str
    date: datetime
    subject: str

    @property
    def short(self) -> str:
        """Return the short hash (7 characters)."""
        return self.sha[:7]


def is_ancestor(remote: GitRemote, path: Path, older: str, newer: str) -> bool:
    """True when ``older`` is ``newer`` or one of its ancestors."""
    if not older or not newer:
        return False
    result = run_git(remote, ["merge-base", "--is-ancestor", older, newer], cwd=path, check=False)
    return result.returncode == 0


def merge_base(remote: GitRemote, path: Path, one: str, two: str) -> str:
    """Return the best common ancestor of two commits, or ``""``."""
    if not one or not two:
        return ""
    result = run_git(remote, ["merge-base", one, two], cwd=path, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def commits(
    remote: GitRemote,
    path: Path,
    revisions: str,
    paths: Sequence[str] = (),
    limit: int = MAX_COMMITS,
) -> list[Commit]:
    """Return the commits of ``git log <revisions> [-- paths]``, newest first."""
    args = ["log", f"--max-count={limit}", "--format=%H%x00%an%x00%aI%x00%s%x00", revisions]
    if paths:
        args += ["--", *paths]
    output = run_git(remote, args, cwd=path).stdout
    found = []
    fields = output.split("\0")
    for index in range(0, len(fields) - 3, 4):
        sha, author, date, subject = (field.strip() for field in fields[index : index + 4])
        found.append(Commit(sha, author, datetime.fromisoformat(date), subject))
    return found


def last_commit(remote: GitRemote, path: Path, revision: str, relative: str) -> Commit | None:
    """Return the last commit of ``revision`` that changed ``<folder>/<relative>``."""
    found = commits(remote, path, revision, [f"{remote.prefix}{relative}"], limit=1)
    return found[0] if found else None


def node_files(files: dict[str, bytes]) -> dict[str, tuple[str, bytes, str]]:
    """Group the files of ``configs/`` by node: ``{path: (node name, content, digest)}``.

    ``configs/<node>.cfg`` gives its bytes; ``configs/<node>/...`` gives a tar of the folder
    (members sorted, no time: the same files give the same bytes). Files of no node (another
    extension at the top of ``configs/``) keep their path with no node name. The digest is the
    one of ``fetch.group_files`` and ``status.config_digest``.
    """
    grouped: dict[str, tuple[str, bytes, str]] = {}
    folders: dict[str, list[tuple[str, bytes]]] = {}
    for name, data in files.items():
        rest = name[len(CONFIGS) :]
        if "/" in rest:
            node, member = rest.split("/", 1)
            folders.setdefault(node, []).append((member, data))
        elif rest.endswith(".cfg") and len(rest) > 4:
            grouped[name] = (rest[:-4], data, sha256(data))
        else:
            grouped[name] = ("", data, sha256(data))
    for node, members in folders.items():
        grouped[f"{CONFIGS}{node}/"] = (node, make_tar(members), tree_digest(members))
    return grouped


def read_nodes(remote: GitRemote, path: Path, commit: str) -> dict[str, tuple[str, bytes, str]]:
    """Return ``node_files`` of the files under ``<folder>/configs/`` at ``commit``."""
    return node_files(tree_files(remote, path, commit))


def make_tar(members: list[tuple[str, bytes]]) -> bytes:
    """Return a tar archive of ``(relative path, bytes)``, the same bytes for the same files."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, data in sorted(members):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()
