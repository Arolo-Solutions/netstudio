"""Git status of the nodes of a linked lab.

A node is compared through one sha256 per configuration: the sha256 of the file
(``configs/<node>.cfg``, the same as ``NodeConfig.sha256`` of a text version), or for a
multi-file configuration (``configs/<node>/``, a tar in NetStudio) the sha256 of the sorted
``<path>\\0<sha256 of the file>`` lines of its files, computed the same way on both sides.

Status of a node, from its latest saved version against
the base commit (last pull or push) and the remote commit: in sync, changed in NetStudio,
changed in the repository, changed on both sides.

Before the first pull or push (no base commit) the repository file is
compared with every saved version of the node (``first_sync``): equal to the latest, in sync;
equal to an older one, changed in NetStudio (the repository is behind); equal to none, changed
in the repository, or on both sides when NetStudio has a version newer than the link. The
Configurations tab, the commit dialog and the pull preview all use this one rule.
"""

import hashlib
from collections.abc import Iterable

from apps.gitsync.models import GitFileState, GitRemote
from apps.labs.models import Node, NodeConfig
from apps.labs.services.configs import ConfigRefused, _tar_files, config_bytes

SYNC = "sync"
LOCAL = "local"
REMOTE = "remote"
BOTH = "both"

#: Badge class and label of each status.
BADGES = {
    SYNC: ("badge--green", "In sync"),
    LOCAL: ("badge--blue", "Changed in NetStudio"),
    REMOTE: ("badge--amber", "Changed in the repository"),
    BOTH: ("badge--rose", "Changed on both sides"),
}


def sha256(data: bytes) -> str:
    """Return the hex sha256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


def tree_digest(files: Iterable[tuple[str, bytes]]) -> str:
    """Return the digest of a multi-file configuration from its ``(relative path, bytes)``."""
    lines = sorted(f"{path}\0{sha256(data)}\n" for path, data in files)
    return sha256("".join(lines).encode())


def config_digest(config: NodeConfig) -> str:
    """Return the digest of a saved version, comparable with ``GitFileState`` values.

    An archive past the extraction limits (``ConfigRefused``, one stored before they were
    checked at upload) cannot be read as files: its own digest stands for it, so it shows as
    changed in NetStudio and its commit says why it is refused (``commit._write_node``).
    """
    if not config.file:
        return config.sha256
    try:
        return tree_digest(_tar_files(config_bytes(config)))
    except ConfigRefused:
        return config.sha256


def derive(latest: str, state: GitFileState | None) -> str:
    """Return the status from the digest of the latest version and the file state, or ``""``.

    The NetStudio side of a node is its latest saved version. A node without one (never
    saved, or every version deleted) is changed in the repository when the repository has its
    file (a pull brings it back), and has no status otherwise.
    """
    base = state.base_sha256 if state else ""
    remote = state.remote_sha256 if state else ""
    if not latest:
        return REMOTE if remote else ""
    changed_here = bool(latest) and latest != base
    changed_there = remote != base
    if changed_here and changed_there:
        return SYNC if latest == remote else BOTH
    if changed_here:
        return LOCAL
    if changed_there:
        return REMOTE
    return SYNC


def first_sync(remote: GitRemote, versions: list[NodeConfig], there: str) -> str:
    """Return the status of a node before the first pull or push (no base commit).

    ``versions`` are the saved versions of the node, newest first (at least one); ``there``
    the digest of its file at the remote commit (``""``: no file).
    """
    if not there:
        return LOCAL
    if config_digest(versions[0]) == there:
        return SYNC
    if any(config_digest(config) == there for config in versions[1:]):
        return LOCAL
    linked = remote.created_at
    return BOTH if linked is not None and versions[0].created_at > linked else REMOTE


def node_status(remote: GitRemote, versions: list[NodeConfig], state: GitFileState | None) -> str:
    """Return the Git status of a node from its saved versions (newest first) and file state."""
    if not remote.base_head and versions and state is not None and state.remote_sha256:
        return first_sync(remote, versions, state.remote_sha256)
    return derive(config_digest(versions[0]) if versions else "", state)


def all_versions(nodes: Iterable[Node]) -> dict[int, list[NodeConfig]]:
    """Return every saved version of each node, newest first, by node id."""
    found: dict[int, list[NodeConfig]] = {node.pk: [] for node in nodes}
    configs = NodeConfig.objects.filter(node_id__in=list(found)).order_by("node_id", "-version")
    for config in configs:
        found[config.node_id].append(config)
    return found


def latest_versions(nodes: Iterable[Node]) -> dict[int, NodeConfig]:
    """Return the latest saved version of each node, by node id."""
    ids = [node.pk for node in nodes]
    configs = (
        NodeConfig.objects.filter(node_id__in=ids)
        .order_by("node_id", "-version")
        .distinct("node_id")
    )
    return {config.node_id: config for config in configs}


def node_statuses(remote: GitRemote, nodes: Iterable[Node]) -> dict[int, str]:
    """Return the Git status of each node of ``nodes`` (routers and firewalls), by node id."""
    nodes = list(nodes)
    states = {state.node_id: state for state in remote.file_states.exclude(node=None)}
    if remote.base_head:
        versions = {pk: [config] for pk, config in latest_versions(nodes).items()}
    else:
        versions = all_versions(nodes)
    return {
        node.pk: node_status(remote, versions.get(node.pk, []), states.get(node.pk))
        for node in nodes
    }


def attach_statuses(remote: GitRemote | None, nodes: list[Node]) -> None:
    """Set ``git_status`` and ``git_badge`` (class, label) on each node; empty when unlinked."""
    statuses = node_statuses(remote, nodes) if remote is not None else {}
    for node in nodes:
        node.git_status = statuses.get(node.pk, "")
        node.git_badge = BADGES.get(node.git_status)
