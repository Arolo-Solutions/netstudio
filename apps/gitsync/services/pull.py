"""Pull of the configurations changed in the repository.

``pull_preview`` (read-only) lists the new commits touching the lab folder, per node the change
against its latest saved version, the ignored files, and the conflicts: files changed both by
the commits waiting in NetStudio and in the repository, with different content (against the
merge base of the two, which is ``base_head`` unless the history was rewritten).

``pull`` refuses when the repository moved since the preview. Without local commits: fast
forward. With local commits: ``git rebase origin/<branch>`` with a merge driver that always
fails, so that every file changed on both sides stops the rebase (git would merge the lines
otherwise): NetStudio writes the side chosen per node (``netstudio`` or ``repository``),
``git add``, ``git rebase --continue``; any other failure runs ``git rebase --abort`` and nothing
is written. Then each changed file of ``configs/`` that differs from the latest saved version of
its node becomes a new version, origin ``git``: used at the next start only, a pull never
touches a running node.

A node with no saved version whose file is in the repository (every version deleted after a
push) is "changed in the repository" (``status.derive``): the pull brings its file back as a
version even when the branch did not move.

Before the first pull or push (no ``base_head``) a repository file equal to one of the saved
versions of its node is no change (``status.first_sync``): the preview
does not list it and the pull makes no version of it; the commits are still recorded as pulled.
Each listed node has a choice: take the repository version (the default when only the
repository changed) or keep the NetStudio version (the default when both changed): a kept node
gets no new version, its next commit pushes the NetStudio version.

The move of HEAD and the save of what it brought are not atomic: the pull records where HEAD
was first (``workdir.mark_pull``), saves the versions and ``base_head`` in one transaction,
and the next opening of the working copy undoes a pull left half done
(``workdir.undo_interrupted_pull``), so that nothing fetched is skipped or overwritten.
"""

import difflib
import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitError
from apps.gitsync.services.fetch import fetch_branch, read_state, rev_parse, save_state
from apps.gitsync.services.history import (
    Commit,
    commits,
    is_ancestor,
    last_commit,
    merge_base,
    open_workdir,
    read_nodes,
)
from apps.gitsync.services.run import GitCommandError, run_git
from apps.gitsync.services.status import (
    BADGES,
    BOTH,
    LOCAL,
    REMOTE,
    SYNC,
    all_versions,
    config_digest,
    first_sync,
    latest_versions,
)
from apps.gitsync.services.workdir import end_pull, mark_pull
from apps.labs.models import Node, NodeConfig
from apps.labs.services.configs import (
    ConfigRefused,
    _tar_files,
    add_version,
    config_text,
    parse_config,
)
from apps.labs.services.console_text import config_warning, console_warning

logger = logging.getLogger(__name__)

NETSTUDIO = "netstudio"
REPOSITORY = "repository"
RESOLUTIONS = (NETSTUDIO, REPOSITORY)
#: Most rebase stops handled before giving up (one per local commit with a conflict).
MAX_REBASE_STEPS = 200


def _no_log(line: str) -> None:
    """Default ``log`` of the services: drop the line."""


@dataclass
class PullNode:
    """One node of the pull preview: its change, or its conflict."""

    node: Node
    path: str
    conflict: bool
    diff: list[str]
    next_version: int
    comment: str
    local_commit: str = ""
    remote_commit: str = ""
    #: The pull dialog: the choice checked (``""`` for the default), and why it was refused.
    choice: str = ""
    errors: list[str] = field(default_factory=list)
    #: Why the pull ignores the repository file (``ConfigRefused``), or ``""``.
    refused: str = ""
    #: Non-ASCII in the repository version of a VM-based kind, or ``""``.
    warning: str = ""

    def __post_init__(self) -> None:
        """Check the default choice: keep NetStudio when both sides changed, else take Git."""
        if not self.choice:
            self.choice = NETSTUDIO if self.conflict else REPOSITORY

    @property
    def badge(self) -> tuple[str, str]:
        """Return the class and label of the Git status badge."""
        return BADGES[BOTH if self.conflict else REMOTE]

    @property
    def latest_version(self) -> int:
        """Return the number of the latest saved version (0: none, nothing to keep)."""
        return self.next_version - 1


@dataclass
class PullPreview:
    """What the pull dialog shows; nothing is written."""

    remote_head: str = ""
    commits: list[Commit] = field(default_factory=list)
    nodes: list[PullNode] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    moved: bool = False

    @property
    def can_pull(self) -> bool:
        """True when the branch moved or a node without a saved version has a file to bring."""
        return self.moved or bool(self.nodes)

    @property
    def conflicts(self) -> list[PullNode]:
        """Return the nodes changed on both sides, which need a choice."""
        return [item for item in self.nodes if item.conflict]


@dataclass
class PullResult:
    """What ``pull`` did: commits brought in, versions created, files ignored."""

    head: str = ""
    #: The repository commit the lab is at after the pull (``remote_head``).
    pulled: str = ""
    commits: int = 0
    versions: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    #: Why each ignored file was refused (``ConfigRefused``); the others are of no node.
    reasons: dict[str, str] = field(default_factory=dict)
    #: Console warnings of the new versions (non-ASCII for a VM-based kind).
    warnings: list[str] = field(default_factory=list)

    @property
    def ignored_text(self) -> str:
        """Return the ignored files with their reason, for the summary, or ``""``."""
        if not self.ignored:
            return ""
        unknown = "no router or firewall of the lab"
        items = [f"{name} ({self.reasons.get(name, unknown)})" for name in self.ignored]
        return f"Ignored: {', '.join(items)}."


def _tar_text(data: bytes) -> str:
    """Return the text of a multi-file configuration (``### path`` before each file).

    A folder past the extraction limits is not shown (``ConfigRefused``, as ``config_text``);
    the pull then ignores it and says why (``_save_version``).
    """
    parts = []
    try:
        files = _tar_files(data)
    except ConfigRefused as exc:
        return f"[not shown: {exc}]\n"
    for path, content in files:
        if b"\x00" in content:
            parts.append(f"### {path} (binary, {len(content)} bytes)\n")
            continue
        text = content.decode("utf-8", errors="replace")
        parts.append(f"### {path}\n{text}" + ("" if text.endswith("\n") else "\n"))
    return "".join(parts)


def _refusal(data: bytes) -> str:
    """Return why ``add_version`` would refuse ``data`` (size, archive limits), or ``""``."""
    try:
        parse_config(data)
    except ConfigRefused as exc:
        return str(exc)
    return ""


def _diff(
    latest: NodeConfig | None, data: bytes, is_tar: bool, label: str, refused: str = ""
) -> list[str]:
    """Return the unified diff from the latest saved version to the repository file.

    A file the pull ignores (``refused``, from ``_refusal``) is not shown, with the same reason
    as its card: one wording for one limit (O10 tester note).
    """
    old = config_text(latest).splitlines() if latest is not None else []
    if refused:
        new = [f"[not shown: {refused}]"]
    elif is_tar:
        new = _tar_text(data).splitlines()
    else:
        new = data.decode("utf-8", errors="replace").splitlines()
    return list(
        difflib.unified_diff(
            old,
            new,
            fromfile=f"v{latest.version}" if latest else "none",
            tofile=label,
            lineterm="",
        )
    )


def _lab_nodes(remote: GitRemote) -> dict[str, Node]:
    """Return the routers and firewalls of the lab, by name."""
    return {node.name: node for node in remote.lab.nodes.with_configs().select_related("template")}


def pull_preview(remote: GitRemote) -> PullPreview:
    """Fetch, then return what a pull would bring; nothing is written."""
    with open_workdir(remote) as path:
        fetch_branch(remote, path)
        save_state(remote, read_state(remote, path))
        head = rev_parse(remote, path, "HEAD")
        remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
        preview = PullPreview(remote_head=remote_head)
        nodes = _lab_nodes(remote)
        latest = latest_versions(nodes.values())
        if not _to_pull(remote, path, head, remote_head):
            for name, node, data in _missing(remote, path, remote_head, nodes, latest):
                last = last_commit(remote, path, remote_head, name)
                refused = _refusal(data)
                label = last.short if last else ""
                preview.nodes.append(
                    PullNode(
                        node=node,
                        path=name,
                        conflict=False,
                        diff=_diff(None, data, name.endswith("/"), label, refused),
                        next_version=1,
                        comment=_comment(last),
                        remote_commit=last.short if last else "",
                        refused=refused,
                        warning=_warning(node, name, data, refused),
                    )
                )
            return preview
        preview.moved = True
        base = rev_parse(remote, path, remote.base_head) if remote.base_head else ""
        revisions = f"{base}..{remote_head}" if base else remote_head
        preview.commits = commits(remote, path, revisions, remote.pathspecs)
        has_local = bool(head) and not is_ancestor(remote, path, head, remote_head)
        common = merge_base(remote, path, head, remote_head)
        theirs = read_nodes(remote, path, remote_head)
        ours = read_nodes(remote, path, head) if has_local else {}
        at_merge_base = read_nodes(remote, path, common) if common else {}
        # Before the first pull or push, a file is compared with every version of its node.
        first = not remote.base_head
        versions = all_versions(nodes.values()) if first else {}
        for name, (node_name, data, digest) in sorted(theirs.items()):
            node = nodes.get(node_name) if node_name else None
            if node is None:
                preview.ignored.append(name)
                continue
            config = latest.get(node.pk)
            mine = ours.get(name, ("", b"", ""))[2]
            before = at_merge_base.get(name, ("", b"", ""))[2]
            conflict = has_local and mine != before and mine != digest and digest != before
            if first and config is not None:
                state = first_sync(remote, versions[node.pk], digest)
                if state in (SYNC, LOCAL) and not conflict:
                    continue
                conflict = conflict or state == BOTH
            elif not first:
                # Unchanged in the repository: nothing to bring, unless the node has no version.
                if at_merge_base.get(name, ("", b"", ""))[2] == digest and config is not None:
                    continue
                if not conflict and config is not None and config_digest(config) == digest:
                    continue
            # A file of a node with no version may be older than the commits to pull.
            last = last_commit(remote, path, revisions, name) or last_commit(
                remote, path, remote_head, name
            )
            local_last = None
            if conflict:
                local_last = last_commit(remote, path, f"{remote_head}..{head}", name)
            is_tar = name.endswith("/")
            refused = _refusal(data)
            label = last.short if last else remote_head[:7]
            preview.nodes.append(
                PullNode(
                    node=node,
                    path=name,
                    conflict=conflict,
                    diff=_diff(config, data, is_tar, label, refused),
                    next_version=(config.version + 1) if config else 1,
                    comment=_comment(last),
                    local_commit=local_last.short if local_last else "",
                    remote_commit=last.short if last else "",
                    refused=refused,
                    warning=_warning(node, name, data, refused),
                )
            )
    return preview


def _warning(node: Node, name: str, data: bytes, refused: str) -> str:
    """Return the console warning of the repository version of ``node`` (text only), or ""."""
    if refused or name.endswith("/"):
        return ""
    text = data.decode("utf-8", errors="replace")
    return console_warning(node.template.kind, text, f"The repository version of {node.name}")


def _to_pull(remote: GitRemote, path: Path, head: str, remote_head: str) -> bool:
    """True when the repository has something NetStudio has not pulled.

    Before the first pull (no ``base_head``) every file of the branch is new to NetStudio,
    even when the working copy was just cloned at the head of the branch.
    """
    if not remote_head:
        return False
    if not remote.base_head:
        return True
    return remote_head != head and not is_ancestor(remote, path, remote_head, head)


def _missing(
    remote: GitRemote,
    path: Path,
    commit: str,
    nodes: dict[str, Node],
    latest: dict[int, NodeConfig],
) -> list[tuple[str, Node, bytes]]:
    """Return ``(path, node, content)`` of the files at ``commit`` of nodes with no version."""
    if not commit:
        return []
    found = []
    for name, (node_name, data, _digest) in sorted(read_nodes(remote, path, commit).items()):
        node = nodes.get(node_name) if node_name else None
        if node is not None and node.pk not in latest:
            found.append((name, node, data))
    return found


def _known_digests(nodes) -> dict[int, set[str]]:
    """Return the digests of every saved version of each node, by node id."""
    return {
        pk: {config_digest(config) for config in found} for pk, found in all_versions(nodes).items()
    }


def _comment(commit: Commit | None) -> str:
    """Return the comment of a pulled version: ``<short sha> <subject>``."""
    if commit is None:
        return ""
    return f"{commit.short} {commit.subject}"[:500]


def _resolve(
    remote: GitRemote, path: Path, resolutions: dict[str, str], log: Callable[[str], None]
) -> None:
    """Write the chosen side of every conflicted file, then ``git add`` it."""
    output = run_git(remote, ["diff", "--name-only", "--diff-filter=U", "-z"], cwd=path).stdout
    prefix = remote.prefix
    for name in sorted(item for item in output.split("\0") if item):
        relative = name[len(prefix) :] if name.startswith(prefix) else ""
        node = _node_of(relative)
        if node:
            choice = resolutions.get(node, REPOSITORY)
        elif relative == f"{remote.lab.name}.clab.yml":
            # Written by NetStudio at each commit, never read back.
            choice = NETSTUDIO
        else:
            choice = REPOSITORY
        # In a rebase, "ours" is the repository and "theirs" the commit of NetStudio.
        side = "--ours" if choice == REPOSITORY else "--theirs"
        checkout = run_git(remote, ["checkout", side, "--", name], cwd=path, check=False)
        if checkout.returncode == 0:
            run_git(remote, ["add", "--", name], cwd=path)
        else:
            # Deleted on the chosen side.
            run_git(remote, ["rm", "--quiet", "--force", "--", name], cwd=path)
        log(f"conflict {name}: {'NetStudio' if choice == NETSTUDIO else 'repository'} version kept")


def _node_of(relative: str) -> str:
    """Return the node name of ``configs/<node>.cfg`` or ``configs/<node>/...``, or ``""``."""
    if not relative.startswith("configs/"):
        return ""
    rest = relative[len("configs/") :]
    if "/" in rest:
        return rest.split("/", 1)[0]
    return rest[:-4] if rest.endswith(".cfg") and len(rest) > 4 else ""


def _rebase(
    remote: GitRemote,
    path: Path,
    user,
    resolutions: dict[str, str],
    log: Callable[[str], None],
) -> None:
    """Put the commits of NetStudio on top of the repository; abort on any other failure."""
    name = (user.get_full_name() or user.get_username()) if user is not None else "NetStudio"
    email = getattr(user, "email", "") or "netstudio@invalid"
    with tempfile.TemporaryDirectory(prefix="ns-attrs-") as scratch:
        attributes = Path(scratch) / "attributes"
        attributes.write_text("* merge=netstudio\n")
        config = [
            "-c",
            f"core.attributesFile={attributes}",
            "-c",
            "merge.netstudio.name=NetStudio: a file changed on both sides is a conflict",
            "-c",
            "merge.netstudio.driver=false",
            "-c",
            "user.name=NetStudio",
            "-c",
            f"user.email={email}",
        ]
        env = {"GIT_EDITOR": "true", "GIT_COMMITTER_NAME": "NetStudio"}
        log(f"rebase the NetStudio commits on origin/{remote.branch} (as {name})")
        try:
            result = run_git(
                remote,
                [*config, "rebase", "--quiet", f"origin/{remote.branch}"],
                cwd=path,
                check=False,
                extra_env=env,
            )
            steps = 0
            while result.returncode != 0:
                steps += 1
                unmerged = run_git(
                    remote, ["diff", "--name-only", "--diff-filter=U"], cwd=path
                ).stdout.strip()
                if not unmerged or steps > MAX_REBASE_STEPS:
                    raise GitCommandError(
                        "The rebase of the NetStudio commits failed.", result.stderr
                    )
                _resolve(remote, path, resolutions, log)
                result = run_git(
                    remote,
                    [*config, "rebase", "--continue"],
                    cwd=path,
                    check=False,
                    extra_env=env,
                )
        except GitError:
            run_git(remote, ["rebase", "--abort"], cwd=path, check=False)
            raise


@dataclass(frozen=True)
class LocalCommit:
    """A commit of NetStudio replayed by the rebase: what tells it apart once rewritten."""

    sha: str
    #: Author date and message: a rebase keeps both.
    key: str
    #: ``(path, blob)`` of every file the commit writes or deletes.
    files: frozenset[tuple[str, str]]


def _local_commits(remote: GitRemote, path: Path, revisions: str) -> list[LocalCommit]:
    """Return the commits of ``revisions``, oldest first (the order a rebase replays them)."""
    output = run_git(
        remote, ["log", "--reverse", "--format=%H%x00%at%x00%B%x01", revisions], cwd=path
    ).stdout
    found = []
    for record in output.split("\x01"):
        record = record.strip("\n")
        if record:
            sha, stamp, message = record.split("\0", 2)
            found.append(
                LocalCommit(sha, f"{stamp}\0{message.strip()}", _commit_files(remote, path, sha))
            )
    return found


def _commit_files(remote: GitRemote, path: Path, sha: str) -> frozenset[tuple[str, str]]:
    """Return ``(path, blob)`` of each file ``sha`` changes (the null blob for a deletion)."""
    output = run_git(
        remote, ["diff-tree", "-r", "--root", "--no-commit-id", "-z", sha], cwd=path
    ).stdout
    fields = output.split("\0")
    changed = set()
    # Pairs of ":<old mode> <new mode> <old blob> <new blob> <status>" and the path.
    for meta, name in zip(fields[0::2], fields[1::2], strict=False):
        if meta.startswith(":"):
            changed.add((name, meta.split()[3]))
    return frozenset(changed)


def _remap_versions(remote: GitRemote, before: list[LocalCommit], after: list[LocalCommit]) -> None:
    """Point ``NodeConfig.git_commit`` at the commits the rebase rewrote.

    The rebase replays the commits in order and drops the ones left empty (every file taken
    from the repository). So both lists are walked in order: a rebased commit matches the
    next replayed one with the same author date and message whose files it writes the same
    way (a file resolved to the repository side drops out, nothing else changes). Two
    commits with the same message in the same second stay apart. A dropped commit leaves its
    versions without a commit: they never reached the repository.
    """
    position = 0
    for old in before:
        new = ""
        if position < len(after):
            candidate = after[position]
            if candidate.key == old.key and candidate.files <= old.files:
                new = candidate.sha
                position += 1
        if new != old.sha:
            NodeConfig.objects.filter(node__lab=remote.lab, git_commit=old.sha).update(
                git_commit=new
            )


def _save_version(
    remote: GitRemote,
    path: Path,
    commit: str,
    name: str,
    node: Node,
    data: bytes,
    user,
    log: Callable[[str], None],
    result: PullResult,
) -> None:
    """Save the file ``name`` of ``commit`` as a new version of ``node``, origin Git."""
    last = last_commit(remote, path, commit, name)
    try:
        added = add_version(
            node,
            data,
            NodeConfig.Origin.GIT,
            user,
            _comment(last),
            git_commit=last.sha if last else commit,
        )
    except ConfigRefused as exc:
        result.ignored.append(name)
        result.reasons[name] = str(exc)
        log(f"{name} ignored: {exc}")
        return
    if added.created:
        label = f"{node.name} v{added.config.version}"
        result.versions.append(label)
        log(f"{label} saved from {name} (origin Git)")
        if warning := config_warning(added.config):
            result.warnings.append(warning)
            log(f"warning: {warning}")


def pull(
    remote: GitRemote,
    user,
    resolutions: dict[str, str],
    expected_remote_head: str,
    log: Callable[[str], None] = _no_log,
) -> PullResult:
    """Bring the repository changes into the lab; see the module docstring.

    ``resolutions`` maps a node name to ``netstudio`` or ``repository`` for its conflict.
    Raises ``GitError`` when the repository moved since the preview of ``expected_remote_head``.
    """
    result = PullResult()
    with open_workdir(remote) as path:
        log(f"fetch origin {remote.branch} ({remote.url})")
        fetch_branch(remote, path)
        remote_head = rev_parse(remote, path, f"refs/remotes/origin/{remote.branch}")
        if remote_head != expected_remote_head:
            save_state(remote, read_state(remote, path))
            raise GitError(
                "The repository changed since the preview: open Pull again to see the new commits."
            )
        head = rev_parse(remote, path, "HEAD")
        nodes = _lab_nodes(remote)
        if not _to_pull(remote, path, head, remote_head):
            missing = _missing(remote, path, remote_head, nodes, latest_versions(nodes.values()))
            if not missing:
                log("nothing to pull")
                save_state(remote, read_state(remote, path))
                return result
            log(f"no new commit on {remote.branch}: files of nodes with no saved version")
            result.head = head
            result.pulled = remote_head
            for name, node, data in missing:
                _save_version(remote, path, remote_head, name, node, data, user, log, result)
            remote.last_pull_at = timezone.now()
            remote.last_pull_by = user if user is not None and user.is_authenticated else None
            save_state(
                remote, read_state(remote, path), extra_fields=["last_pull_at", "last_pull_by"]
            )
            return result
        base = rev_parse(remote, path, remote.base_head) if remote.base_head else ""
        revisions = f"{base}..{remote_head}" if base else remote_head
        result.commits = len(commits(remote, path, revisions, remote.pathspecs, limit=10_000))
        before = read_nodes(remote, path, head) if head and remote.base_head else {}
        # From the move of HEAD to the save of base_head, an interruption is undone by the
        # next opening of the working copy (workdir.undo_interrupted_pull); what this pull
        # writes in the database is one transaction, so nothing of it stays then.
        mark_pull(remote, path, head)
        with transaction.atomic():
            _apply(remote, path, user, resolutions, log, result, nodes, head, remote_head, before)
        end_pull(remote, path)
    logger.info(
        "Git (lab %s): pulled %s, %s versions", remote.lab_id, remote_head[:7], len(result.versions)
    )
    return result


def _apply(
    remote: GitRemote,
    path: Path,
    user,
    resolutions: dict[str, str],
    log: Callable[[str], None],
    result: PullResult,
    nodes: dict[str, Node],
    head: str,
    remote_head: str,
    before: dict,
) -> None:
    """Move HEAD to the repository (fast-forward or rebase), then save the versions it brings
    and the new ``base_head``, which clears the record of the pull in progress."""
    if not head or is_ancestor(remote, path, head, remote_head):
        run_git(remote, ["reset", "--quiet", "--hard", remote_head], cwd=path)
        log(f"fast-forward {head[:7] or '(empty)'}..{remote_head[:7]}")
    else:
        replayed = _local_commits(remote, path, f"{remote_head}..{head}")
        _rebase(remote, path, user, resolutions, log)
        _remap_versions(remote, replayed, _local_commits(remote, path, f"{remote_head}..HEAD"))
    result.head = rev_parse(remote, path, "HEAD")
    result.pulled = remote_head
    after = read_nodes(remote, path, result.head)
    latest = latest_versions(nodes.values())
    # Before the first pull or push, a file equal to a saved version brings nothing.
    known = _known_digests(nodes.values()) if not remote.base_head else {}
    # Files of no router or firewall of the lab; a refused file says why in its own line.
    unknown = []
    for name, (node_name, data, digest) in sorted(after.items()):
        unchanged = name in before and before[name][2] == digest
        node = nodes.get(node_name) if node_name else None
        if node is None:
            if not unchanged:
                result.ignored.append(name)
                unknown.append(name)
            continue
        config = latest.get(node.pk)
        # Unchanged by the pull: nothing to bring, unless the node has no version.
        if unchanged and config is not None:
            continue
        if config is not None and config_digest(config) == digest:
            continue
        if digest in known.get(node.pk, ()):
            continue
        if config is not None and resolutions.get(node.name) == NETSTUDIO:
            log(f"{node.name}: NetStudio version kept, the repository file not taken")
            continue
        _save_version(remote, path, result.head, name, node, data, user, log, result)
    if unknown:
        log(f"ignored, no router or firewall of the lab: {', '.join(unknown)}")
    remote.base_head = remote_head
    remote.pull_from = ""
    remote.last_pull_at = timezone.now()
    remote.last_pull_by = user if user is not None and user.is_authenticated else None
    save_state(
        remote,
        read_state(remote, path),
        extra_fields=["base_head", "pull_from", "last_pull_at", "last_pull_by"],
    )
