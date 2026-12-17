"""Push of the commits waiting in NetStudio.

``git push --porcelain origin HEAD:<branch>``, never ``--force``. When the branch moved in the
repository since the last pull, git refuses (``[rejected]``, ``fetch first``,
``non-fast-forward``): ``GitPushRejected``, the dialog offers to pull first. ``remote:`` lines of
the server are not shown to the user.

Before the first pull or push (no ``base_head``) the branch moving is not
a refusal when every file of a node at its head is one of the saved versions of that node
(``catch_up``): NetStudio's copy is put on the head of the repository (fast-forward, or its own
commits replayed on top, its side kept), then the commit and the push go on as usual.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from django.utils import timezone

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitBusy, GitError, GitPushRejected, GitReadOnly
from apps.gitsync.services.fetch import fetch, fetch_branch, read_state, rev_parse, save_state
from apps.gitsync.services.history import Commit, commits, is_ancestor, open_workdir, read_nodes
from apps.gitsync.services.pull import NETSTUDIO, _local_commits, _rebase, _remap_versions
from apps.gitsync.services.run import GitCommandError, explain, run_git
from apps.gitsync.services.status import all_versions, config_digest
from apps.gitsync.services.workdir import has_workdir, locked, workdir

logger = logging.getLogger(__name__)

#: Words of a porcelain ``!`` line that mean the branch moved.
_REJECTED = ("[rejected]", "fetch first", "non-fast-forward")


def _no_log(line: str) -> None:
    """Default ``log`` of the services: drop the line."""


@dataclass(frozen=True)
class PushPreview:
    """What the push dialog shows: the commits waiting and whether the branch moved."""

    commits: list[Commit]
    moved: bool
    remote_head: str


@dataclass(frozen=True)
class PushResult:
    """What ``push`` did: ``old..new`` on the branch, or nothing to push."""

    old: str
    new: str

    @property
    def pushed(self) -> bool:
        """True when commits were sent."""
        return bool(self.new) and self.new != self.old


def unpushed(remote: GitRemote, path: Path, remote_head: str) -> list[Commit]:
    """Return the commits of the working copy not in ``remote_head``, newest first."""
    head = rev_parse(remote, path, "HEAD")
    if not head:
        return []
    return commits(remote, path, f"{remote_head}..{head}" if remote_head else head)


def push_preview(remote: GitRemote) -> PushPreview:
    """Fetch, then return the commits waiting in NetStudio and whether the branch moved.

    Before the first pull or push, a branch that ``catch_up`` can follow has not moved.
    """
    fetch(remote)
    with open_workdir(remote) as path:
        head = rev_parse(remote, path, "HEAD")
        remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
        waiting = unpushed(remote, path, remote_head)
        moved = bool(remote_head) and not is_ancestor(remote, path, remote_head, head)
        if moved and not remote.base_head and _known(remote, path, remote_head):
            moved = False
    return PushPreview(waiting, moved, remote_head)


def _known(remote: GitRemote, path: Path, commit: str) -> bool:
    """True when every file of a node at ``commit`` is one of the saved versions of the node.

    Files of no router or firewall of the lab are left out: a pull ignores them too.
    """
    nodes = {node.name: node for node in remote.lab.nodes.with_configs()}
    versions = all_versions(nodes.values())
    for node_name, _data, digest in read_nodes(remote, path, commit).values():
        node = nodes.get(node_name) if node_name else None
        if node is None:
            continue
        if not any(config_digest(config) == digest for config in versions[node.pk]):
            return False
    return True


def catch_up(remote: GitRemote, path: Path, user, log: Callable[[str], None] = _no_log) -> None:
    """Before the first pull or push, put the working copy on the head of the repository.

    Only when the repository holds nothing NetStudio has not saved (``_known``): no local
    commit, a fast-forward; local commits, replayed on top with NetStudio's side kept for each
    file changed on both sides. Otherwise nothing changes (the push is refused: pull first).
    Call it with the lock held, after a fetch.
    """
    if remote.base_head:
        return
    head = rev_parse(remote, path, "HEAD")
    remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
    if not remote_head or head == remote_head or is_ancestor(remote, path, remote_head, head):
        return
    if not _known(remote, path, remote_head):
        return
    if not head or is_ancestor(remote, path, head, remote_head):
        run_git(remote, ["reset", "--quiet", "--hard", remote_head], cwd=path)
        log(f"first sync: fast-forward {head[:7] or '(empty)'}..{remote_head[:7]}")
        return
    replayed = _local_commits(remote, path, f"{remote_head}..{head}")
    names = remote.lab.nodes.with_configs().values_list("name", flat=True)
    _rebase(remote, path, user, dict.fromkeys(names, NETSTUDIO), log)
    _remap_versions(remote, replayed, _local_commits(remote, path, f"{remote_head}..HEAD"))
    log(f"first sync: NetStudio commits put on {remote_head[:7]}")


def unpushed_shas(remote: GitRemote) -> set[str]:
    """Return the shas of the commits not pushed, without waiting nor cloning (badges).

    Empty when the working copy is missing, busy or unreadable.
    """
    if not has_workdir(remote):
        return set()
    try:
        with locked(remote, wait=0):
            path = workdir(remote)
            head = rev_parse(remote, path, "HEAD")
            if not head:
                return set()
            remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
            revisions = f"{remote_head}..{head}" if remote_head else head
            output = run_git(remote, ["rev-list", revisions], cwd=path).stdout
    except GitBusy, GitError:
        return set()
    return set(output.split())


def push_locked(
    remote: GitRemote, path: Path, user, log: Callable[[str], None] = _no_log
) -> PushResult:
    """Push HEAD of the working copy ``path`` to the branch (lock held by the caller).

    Raises ``GitReadOnly`` without calling git when the last connection test found read-only
    access.
    """
    if remote.read_only:
        raise GitReadOnly()
    fetch_branch(remote, path)
    catch_up(remote, path, user, log)
    head = rev_parse(remote, path, "HEAD")
    remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
    if not head or head == remote_head or is_ancestor(remote, path, head, remote_head):
        log("nothing to push")
        return PushResult(remote_head, remote_head)
    if remote_head and not is_ancestor(remote, path, remote_head, head):
        # The counts of the bar show the new commits to pull.
        save_state(remote, read_state(remote, path))
        raise GitPushRejected()
    log(f"push {remote.branch} to {remote.url}")
    result = run_git(
        remote,
        ["push", "--porcelain", "origin", f"HEAD:refs/heads/{remote.branch}"],
        cwd=path,
        check=False,
    )
    if result.returncode != 0:
        rejected = any(
            line.startswith("!") and any(word in line for word in _REJECTED)
            for line in result.stdout.splitlines()
        )
        if rejected:
            fetch_branch(remote, path)
            save_state(remote, read_state(remote, path))
            raise GitPushRejected()
        reason = explain(result.stderr, writing=True)
        # ``failed to push some refs`` says nothing: the porcelain ``!`` line says why
        # (``[remote rejected] (pre-receive hook declined)``).
        refused = [
            line.split("\t")[-1].strip()
            for line in result.stdout.splitlines()
            if line.startswith("!") and "\t" in line
        ]
        if refused and "failed to push" in reason:
            reason = f"The server refused the push: {refused[-1]}"
        raise GitCommandError(reason, result.stderr, result.returncode)
    run_git(remote, ["update-ref", f"refs/remotes/origin/{remote.branch}", head], cwd=path)
    remote.base_head = head
    remote.last_push_at = timezone.now()
    remote.last_push_by = user if user is not None and user.is_authenticated else None
    save_state(
        remote,
        read_state(remote, path),
        extra_fields=["base_head", "last_push_at", "last_push_by"],
    )
    old = remote_head[:7] or "(new branch)"
    log(f"push {remote.branch} {old}..{head[:7]}")
    logger.info("Git (lab %s): pushed %s..%s", remote.lab_id, remote_head[:7], head[:7])
    return PushResult(remote_head, head)


def push(remote: GitRemote, user, log: Callable[[str], None] = _no_log) -> PushResult:
    """Send the commits waiting in NetStudio to the branch; never forces.

    Raises ``GitPushRejected`` when the branch moved since the last pull, ``GitReadOnly`` when
    the last connection test found read-only access.
    """
    if remote.read_only:
        raise GitReadOnly()
    with open_workdir(remote) as path:
        return push_locked(remote, path, user, log)
