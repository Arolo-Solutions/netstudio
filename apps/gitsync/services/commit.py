"""Commit of the configurations of a lab.

The dialog lists each router and firewall with the version to commit (by default its latest
saved version) and its Git status. ``commit`` writes ``configs/<node>.cfg`` (or extracts the tar
of a multi-file configuration into ``configs/<node>/``), and at each commit ``<lab>.clab.yml``
and the node files ``files/<node>/<name>`` (what the Export holds, without the packs: the
repository is enough to run the lab; never read back). It commits as the NetStudio user with
``NetStudio`` as committer name, and sets ``NodeConfig.git_commit``. Nodes whose file would not
change are not committed; a change of the topology or of the node files alone is committed;
when no file changes, the operation ends with "no change". Then it pushes, if asked.
"""

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitError, GitPushRejected
from apps.gitsync.services.fetch import (
    CONFIGS,
    fetch_branch,
    read_state,
    rev_parse,
    save_state,
)
from apps.gitsync.services.history import open_workdir
from apps.gitsync.services.push import PushResult, catch_up, push_locked
from apps.gitsync.services.run import GitCommandError, message_lines, run_git
from apps.gitsync.services.status import (
    BADGES,
    BOTH,
    REMOTE,
    SYNC,
    all_versions,
    config_digest,
    node_status,
)
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.services.clab import render_clab_yaml
from apps.labs.services.configs import ConfigRefused, _tar_files, config_bytes
from apps.labs.services.node_options import lab_file_contents

logger = logging.getLogger(__name__)

#: Folder of the node files in the lab folder (``node_file_path``).
NODE_FILES = "files/"
#: Committer name of every NetStudio commit; the email stays the user's.
COMMITTER_NAME = "NetStudio"
#: Longest commit message accepted from the dialog.
MAX_MESSAGE = 2000


def _no_log(line: str) -> None:
    """Default ``log`` of the services: drop the line."""


@dataclass
class CommitRow:
    """One router or firewall of the commit dialog."""

    node: Node
    versions: list[NodeConfig]
    status: str
    note: str
    checked: bool

    @property
    def badge(self) -> tuple[str, str] | None:
        """Return the class and label of the Git status badge."""
        return BADGES.get(self.status)

    @property
    def latest(self) -> NodeConfig | None:
        """Return the latest saved version of the node."""
        return self.versions[0] if self.versions else None


def commit_rows(remote: GitRemote) -> list[CommitRow]:
    """Return the rows of the commit dialog, from the Git state of the last fetch.

    A node is checked by default when its latest version would change the file in NetStudio's
    copy of the repository and the repository has no newer file for it.
    """
    nodes = list(remote.lab.nodes.with_configs().select_related("template").order_by("name"))
    versions = all_versions(nodes)
    states = {state.node_id: state for state in remote.file_states.exclude(node=None)}
    rows = []
    for node in nodes:
        found = versions[node.pk]
        state = states.get(node.pk)
        digest = config_digest(found[0]) if found else ""
        status = node_status(remote, found, state)
        committed = bool(found) and state is not None and state.local_sha256 == digest
        if not found:
            note = "No saved configuration: extract or upload one first"
        elif status == REMOTE:
            note = "Pull first: the repository has a newer file"
        elif committed and status == SYNC:
            note = "No change since the last commit"
        elif committed:
            note = "Already committed, not pushed"
        elif status == BOTH:
            note = "Also changed in the repository: the push asks to pull first"
        else:
            note = ""
        checked = bool(found) and not committed and status != REMOTE
        rows.append(CommitRow(node, found, status, note, checked))
    return rows


def default_message(lab: Lab, items: list[tuple[Node, NodeConfig]]) -> str:
    """Return the prefilled message: ``evpn-fabric: fw1 v2 (before firewall rules)``."""
    parts = []
    for node, config in items:
        part = f"{node.name} v{config.version}"
        if config.comment:
            part += f" ({config.comment})"
        parts.append(part)
    return f"{lab.name}: {', '.join(parts)}" if parts else f"{lab.name}: topology and node files"


@dataclass
class CommitResult:
    """What ``commit`` did: the commit (empty for no change), the nodes, the push."""

    sha: str = ""
    committed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    push: PushResult | None = None
    push_error: str = ""
    #: The ``<lab>.clab.yml`` changed in this commit.
    topology: bool = False
    #: The node files (``files/<node>/<name>``) added, changed or removed in this commit.
    files: list[str] = field(default_factory=list)

    @property
    def short(self) -> str:
        """Return the short hash of the commit."""
        return self.sha[:7]


def _check_inside(root: Path, target: Path) -> None:
    """Refuse ``target`` when a folder between ``root`` (the working copy) and it is a link.

    The repository is the user's: a link there (``configs`` to another folder of the server)
    would send the writes and removals of the commit outside the working copy. A link at the
    leaf itself is removed by the callers, never followed. A part that is a file where a
    folder is needed (a link checked out as a plain file) is refused too.
    """
    relative = target.relative_to(root)
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        shown = current.relative_to(root).as_posix()
        if current.is_symlink():
            raise GitError(
                f"The repository has a symbolic link at {shown}: NetStudio does not write"
                " through links. Replace it with a folder in the repository, then commit again."
            )
        if current.exists() and not current.is_dir():
            raise GitError(
                f"The repository has a file at {shown} where NetStudio needs a folder (a symbolic"
                " link is checked out as a file). Replace it with a folder, then commit again."
            )
    if not target.parent.resolve().is_relative_to(root.resolve()):
        raise GitError(f"{relative.as_posix()} is outside the working copy.")


def _mkdir(root: Path, folder: Path) -> None:
    """Create ``folder`` and its parents under ``root``, never through a link."""
    _check_inside(root, folder / "_")
    folder.mkdir(parents=True, exist_ok=True)


def _write(root: Path, target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` under ``root``, replacing a link at ``target`` itself."""
    _mkdir(root, target.parent)
    if target.is_symlink():
        target.unlink()
    target.write_bytes(data)


def _remove(root: Path, target: Path) -> None:
    """Remove the file, link or folder ``target`` under ``root``; a link is never followed."""
    _check_inside(root, target)
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _write_node(root: Path, configs: Path, node: Node, config: NodeConfig) -> None:
    """Write the version ``config`` of ``node`` as ``<node>.cfg`` or the folder ``<node>/``."""
    single = configs / f"{node.name}.cfg"
    folder = configs / node.name
    data = config_bytes(config)
    files = []
    if config.file:
        # Read first: an archive past the extraction limits (stored before they were checked
        # at upload) refuses the commit and leaves the working copy as it was.
        try:
            files = _tar_files(data)
        except ConfigRefused as exc:
            raise GitError(f"{node.name} v{config.version} cannot be committed: {exc}") from exc
    _remove(root, folder)
    if config.file:
        _remove(root, single)
        for name, content in files:
            _write(root, folder / name, content)
        return
    _write(root, single, data)


def _write_files(root: Path, folder: Path, contents: list[tuple[str, bytes]]) -> None:
    """Replace ``folder`` (``files/`` of the lab) with the node files ``contents``.

    The paths are relative to the lab folder (``files/<node>/<name>``); a file removed from a
    node, or a removed node, leaves the repository at the next commit.
    """
    _remove(root, folder)
    for relative, content in contents:
        _write(root, folder.parent / relative, content)


def _discard(remote: GitRemote, path: Path) -> None:
    """Put the working copy back on its last commit after a failed commit.

    Otherwise the files written before the failure would go into the next commit, under the
    message of another one. A branch with no commit yet only has its index emptied.
    """
    if rev_parse(remote, path, "HEAD"):
        run_git(remote, ["reset", "--quiet", "--hard", "HEAD"], cwd=path, check=False)
    else:
        run_git(remote, ["read-tree", "--empty"], cwd=path, check=False)
    run_git(remote, ["clean", "--quiet", "--force", "-d"], cwd=path, check=False)


def _present(path: Path, specs: list[str]) -> list[str]:
    """Return the ``specs`` of the working copy that hold a file (``git add`` refuses the rest)."""
    return [
        spec
        for spec in specs
        if (path / spec).is_file()
        or ((path / spec).is_dir() and any(p.is_file() for p in (path / spec).rglob("*")))
    ]


def _addable(remote: GitRemote, path: Path) -> list[str]:
    """Return the ``pathspecs`` that hold a file on disk or in the index.

    ``git add`` refuses a path that matches neither; a folder emptied since the last commit
    (the last node file removed) matches the index only, and its removal must be staged.
    """
    present = set(_present(path, remote.pathspecs))
    tracked = run_git(remote, ["ls-files", "-z", "--", *remote.pathspecs], cwd=path).stdout
    return [
        spec
        for spec in remote.pathspecs
        if spec in present
        or any(name == spec or name.startswith(f"{spec}/") for name in tracked.split("\0"))
    ]


def _changed_paths(remote: GitRemote, path: Path) -> list[str]:
    """Return the staged paths, relative to the lab folder."""
    output = run_git(
        remote, ["diff", "--cached", "--name-only", "-z", "--", *remote.pathspecs], cwd=path
    ).stdout
    prefix = remote.prefix
    return [name[len(prefix) :] for name in output.split("\0") if name.startswith(prefix)]


def _identity(user) -> tuple[str, str]:
    """Return the author name and email of ``user`` (SSO account), with a fallback email."""
    name = (user.get_full_name() or user.get_username()) if user is not None else COMMITTER_NAME
    email = getattr(user, "email", "") or f"{user.get_username() if user else 'netstudio'}@invalid"
    return name, email


def commit(
    remote: GitRemote,
    user,
    items: list[tuple[Node, NodeConfig]],
    message: str,
    push: bool,
    log: Callable[[str], None] = _no_log,
) -> CommitResult:
    """Commit the versions ``items`` of the lab of ``remote``, then push if asked.
    Packs are not part of the Git of the lab: they have their own repository.

    A refused or failed push leaves the commit in NetStudio: ``push_error`` says why. On a
    lab whose last connection test found read-only access, no push is attempted.
    """
    if push and remote.read_only:
        log("push skipped: the last connection test found read-only access")
        push = False
    with open_workdir(remote) as path:
        log(f"fetch origin {remote.branch} ({remote.url})")
        fetch_branch(remote, path)
        catch_up(remote, path, user, log)
        try:
            return _commit_locked(remote, path, user, items, message, push, log)
        except Exception:
            _discard(remote, path)
            raise


def _commit_locked(
    remote: GitRemote,
    path: Path,
    user,
    items: list[tuple[Node, NodeConfig]],
    message: str,
    push: bool,
    log: Callable[[str], None],
) -> CommitResult:
    """Write the files, commit and push, with the lock of the working copy ``path`` held."""
    lab = remote.lab
    result = CommitResult()
    lab_dir = path / remote.folder
    configs = lab_dir / CONFIGS
    _mkdir(path, configs)
    for node, config in items:
        _write_node(path, configs, node, config)
    startup = {
        name[len(CONFIGS) : -4]: name
        for name in (p.relative_to(lab_dir).as_posix() for p in configs.glob("*.cfg"))
    }
    clab = lab_dir / f"{lab.name}.clab.yml"
    _write(path, clab, render_clab_yaml(lab, startup).encode())
    _write_files(path, lab_dir / NODE_FILES, lab_file_contents(lab))
    if specs := _addable(remote, path):
        run_git(remote, ["add", "--all", "--", *specs], cwd=path)
    changed = _changed_paths(remote, path)
    for node, config in items:
        label = f"{node.name} v{config.version}"
        prefix = f"{CONFIGS}{node.name}"
        if any(name == f"{prefix}.cfg" or name.startswith(f"{prefix}/") for name in changed):
            result.committed.append(label)
            written = f"{prefix}/" if config.file else f"{prefix}.cfg"
            log(f"write {remote.prefix}{written} (v{config.version})")
        else:
            result.unchanged.append(label)
    if result.unchanged:
        log(f"{', '.join(result.unchanged)} unchanged, not committed")
    result.topology = f"{lab.name}.clab.yml" in changed
    result.files = sorted(name for name in changed if name.startswith(NODE_FILES))
    if result.topology:
        log(f"write {remote.prefix}{lab.name}.clab.yml")
    for name in result.files:
        log(f"write {remote.prefix}{name}")
    if not changed:
        log("no change: nothing to commit")
        save_state(remote, read_state(remote, path))
        return result
    name, email = _identity(user)
    run_git(
        remote,
        [
            "-c",
            f"user.name={name}",
            "-c",
            f"user.email={email}",
            "commit",
            "--quiet",
            "--no-verify",
            "--file",
            "-",
        ],
        cwd=path,
        stdin=message.strip()[:MAX_MESSAGE].encode() + b"\n",
        extra_env={"GIT_COMMITTER_NAME": COMMITTER_NAME},
    )
    result.sha = rev_parse(remote, path, "HEAD")
    log(f'commit {result.short} "{message.strip().splitlines()[0]}" (author {name})')
    done = set(result.committed)
    committed_ids = [
        config.pk for node, config in items if f"{node.name} v{config.version}" in done
    ]
    NodeConfig.objects.filter(pk__in=committed_ids).update(git_commit=result.sha)
    save_state(remote, read_state(remote, path))
    logger.info("Git (lab %s): commit %s", remote.lab_id, result.short)
    if push:
        try:
            result.push = push_locked(remote, path, user, log)
        except GitPushRejected as exc:
            result.push_error = str(exc)
            log(f"push refused: {exc}")
        except GitCommandError as exc:
            # The commit is recorded: the push failing (hook, access) must not hide it.
            for line in message_lines(exc.stderr):
                log(line)
            result.push_error = f"Push failed: {exc}"
            log(f"push failed: {exc}")
    return result
