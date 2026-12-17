"""Working copies of the linked repositories.

``GIT_WORKDIR/<lab_id>/`` is a partial clone of the branch (``--filter=blob:none``) with a
sparse checkout of the lab folder. Cone mode also checks out the files at the repository root:
NetStudio ignores everything outside the folder. A missing working copy is cloned again
(unpushed commits are then lost, the configurations are not: they are in ``NodeConfig``).

One git command at a time per working copy: ``locked()`` takes an exclusive ``flock`` on
``GIT_WORKDIR/<lab_id>.lock``.

A pull moves HEAD (fast-forward or rebase) before it saves what it pulled. It first records
where HEAD was (``GitRemote.pull_from`` and the ref ``refs/netstudio/pull-from``, which keeps
those commits from the garbage collection), and clears the record with ``base_head``. A record
found by ``ensure_workdir`` means the pull stopped in between (a worker that died, an error):
the working copy goes back to where it was (``undo_interrupted_pull``), so the next preview
offers the same commits again and a commit of NetStudio is refused by the repository instead of
overwriting a change it never showed.
"""

import fcntl
import logging
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitBusy
from apps.gitsync.services.run import run_git

logger = logging.getLogger(__name__)

#: Ref that keeps the HEAD of before a pull while it runs.
PULL_REF = "refs/netstudio/pull-from"
#: ``GitRemote.pull_from`` of a pull that started on a working copy with no commit.
UNBORN = "unborn"


def workdir(remote: GitRemote) -> Path:
    """Return the folder of the working copy of the lab of ``remote``."""
    return Path(settings.GIT_WORKDIR) / str(remote.lab_id)


@contextmanager
def locked(remote: GitRemote, wait: float = 30.0) -> Iterator[None]:
    """Hold the lock of the working copy of ``remote``; ``GitBusy`` after ``wait`` seconds."""
    root = Path(settings.GIT_WORKDIR)
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / f"{remote.lab_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GitBusy("Another Git operation is running on this lab.") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def remove_workdir(remote: GitRemote) -> None:
    """Delete the working copy of ``remote`` (unlink, or a new URL, branch or folder)."""
    shutil.rmtree(workdir(remote), ignore_errors=True)


def has_workdir(remote: GitRemote) -> bool:
    """True when the working copy of ``remote`` exists and is a Git repository."""
    return (workdir(remote) / ".git").is_dir()


def branch_exists(remote: GitRemote) -> bool:
    """True when the branch of ``remote`` exists in the repository (``ls-remote``)."""
    result = run_git(remote, ["ls-remote", "--heads", remote.url, f"refs/heads/{remote.branch}"])
    return bool(result.stdout.strip())


def _sparse_folder(remote: GitRemote, path: Path) -> None:
    """Make the sparse checkout of the working copy cover the folder of ``remote``.

    A copy kept from an earlier link (another folder of the same repository) would otherwise
    refuse ``git add`` of the lab files.
    """
    listed = run_git(remote, ["sparse-checkout", "list"], cwd=path, check=False)
    if listed.returncode == 0 and listed.stdout.splitlines() == remote.sparse_dirs:
        return
    run_git(remote, ["sparse-checkout", "set", "--", *remote.sparse_dirs], cwd=path)


def _origin_is(remote: GitRemote, path: Path) -> bool:
    """True when ``origin`` of the working copy at ``path`` is exactly ``remote.url``.

    git compares the stored value itself (``--fixed-value``, exit 0 on a match): the stdout of
    ``run_git`` is scrubbed of URL user info (``ssh://git@host/...`` comes back without
    ``git@``), so it is never compared with the raw URL.
    """
    result = run_git(
        remote,
        ["config", "--get", "--fixed-value", "remote.origin.url", remote.url],
        cwd=path,
        check=False,
    )
    return result.returncode == 0


def mark_pull(remote: GitRemote, path: Path, head: str) -> None:
    """Record that a pull is about to move HEAD from ``head`` (``""``: no commit yet).

    Saved at once, outside the transaction of the pull, so that it outlives an interruption.
    """
    if head:
        run_git(remote, ["update-ref", PULL_REF, head], cwd=path)
    remote.pull_from = head or UNBORN
    GitRemote.objects.filter(pk=remote.pk).update(pull_from=remote.pull_from)


def end_pull(remote: GitRemote, path: Path) -> None:
    """Drop the ref of a pull whose result is saved (``pull_from`` cleared with it)."""
    run_git(remote, ["update-ref", "-d", PULL_REF], cwd=path, check=False)


def undo_interrupted_pull(remote: GitRemote, path: Path) -> bool:
    """Put the working copy back where an interrupted pull found it; True when one was found.

    A rebase stopped halfway is aborted, then HEAD and the files go back to the recorded
    commit (or to no commit). The record is cleared: the next preview lists the commits again.
    A working copy cloned again since has nothing to put back.
    """
    stored = GitRemote.objects.filter(pk=remote.pk).values_list("pull_from", flat=True).first()
    if not stored:
        return False
    run_git(remote, ["rebase", "--abort"], cwd=path, check=False)
    if stored == UNBORN:
        run_git(remote, ["update-ref", "-d", "HEAD"], cwd=path, check=False)
        run_git(remote, ["rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", "."], cwd=path)
        run_git(remote, ["clean", "-f", "-d", "-q"], cwd=path)
    else:
        found = run_git(
            remote,
            ["rev-parse", "--verify", "--quiet", f"{PULL_REF}^{{commit}}"],
            cwd=path,
            check=False,
        )
        if found.returncode == 0:
            run_git(remote, ["reset", "--quiet", "--hard", found.stdout.strip()], cwd=path)
    end_pull(remote, path)
    remote.pull_from = ""
    GitRemote.objects.filter(pk=remote.pk).update(pull_from="")
    logger.warning(
        "Git (lab %s): an interrupted pull was undone, the working copy is back at %s",
        remote.lab_id,
        stored[:7],
    )
    return True


def ensure_workdir(remote: GitRemote) -> Path:
    """Return the working copy of ``remote``, cloning it first if it is missing.

    A kept copy gets the sparse checkout of the current folder (it may come from a link to
    another folder of the same repository).

    An existing branch is cloned partially with a sparse checkout of the folder. A branch that
    does not exist yet (the first push creates it) gives an empty repository with ``origin``
    set and the same sparse checkout. Call it with the lock held. An interrupted pull is undone
    first (``undo_interrupted_pull``).
    """
    path = workdir(remote)
    if has_workdir(remote) and _origin_is(remote, path):
        _sparse_folder(remote, path)
        undo_interrupted_pull(remote, path)
        return path
    # Missing, or left by an earlier link of the lab to another repository: start again.
    shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if branch_exists(remote):
            run_git(
                remote,
                [
                    "clone",
                    "--quiet",
                    "--no-tags",
                    "--filter=blob:none",
                    "--sparse",
                    "--branch",
                    remote.branch,
                    "--",
                    remote.url,
                    str(path),
                ],
            )
        else:
            run_git(remote, ["init", "--quiet", "--initial-branch", remote.branch, str(path)])
            run_git(remote, ["remote", "add", "origin", remote.url], cwd=path)
            run_git(remote, ["config", "remote.origin.promisor", "true"], cwd=path)
            run_git(remote, ["config", "remote.origin.partialclonefilter", "blob:none"], cwd=path)
            run_git(remote, ["sparse-checkout", "init", "--cone"], cwd=path)
        run_git(remote, ["sparse-checkout", "set", "--", *remote.sparse_dirs], cwd=path)
    except Exception:
        shutil.rmtree(path, ignore_errors=True)
        raise
    # Nothing of an interrupted pull is left in a new clone: its record goes.
    undo_interrupted_pull(remote, path)
    return path
