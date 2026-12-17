"""What a topology save changed, for the Activity tab of the lab.

``topology_changes(before, after, pending)`` compares the stored topology with the saved
payload and returns one line per change (``Node added: r1``); ``save_summary(lines)`` gives the
title of the activity row (``Topology saved: 1 node, 1 link added``).
"""

from dataclasses import replace

from apps.labs.services.topology.payload import (
    ForwardSpec,
    LinkSpec,
    NodeSpec,
    Topology,
    is_client_id,
)

#: Line prefixes counted in the summary: prefix, singular, plural, verb.
_COUNTED = [
    ("Stack added", "stack", "stacks", "added"),
    ("Stack removed", "stack", "stacks", "removed"),
    ("Node added", "node", "nodes", "added"),
    ("Link added", "link", "links", "added"),
    ("Volume added", "volume", "volumes", "added"),
    ("Port forward added", "port forward", "port forwards", "added"),
    ("Node removed", "node", "nodes", "removed"),
    ("Link removed", "link", "links", "removed"),
    ("Volume removed", "volume", "volumes", "removed"),
    ("Port forward removed", "port forward", "port forwards", "removed"),
    ("Node edited", "node", "nodes", "edited"),
    ("Link edited", "link", "links", "edited"),
]


def topology_changes(
    before: Topology, after: Topology, pending: bool, removing: frozenset[int] = frozenset()
) -> list[str]:
    """Return one line per change from ``before`` (stored) to ``after`` (saved).

    ``pending``: the lab is deployed, forward changes wait for the next start.
    ``removing``: ids of the rules already pending removal (not a change of this save).
    """
    lines: list[str] = []
    old_stacks = {stack.id for stack in before.stacks}
    new_stacks = {stack.id for stack in after.stacks}
    lines += [f"Stack added: {s.name} ({s.stack})" for s in after.stacks if s.id not in old_stacks]
    lines += [f"Stack removed: {s.name}" for s in before.stacks if s.id not in new_stacks]
    old_nodes = {node.id: node for node in before.nodes}
    new_ids = {node.id for node in after.nodes}
    moved = False
    for node in after.nodes:
        old = old_nodes.get(node.id)
        if old is None:
            lines.append(f"Node added: {node.name}")
            continue
        if _settings(old) != _settings(node):
            lines.append(f"Node edited: {node.name}")
        if _login(old) != _login(node):
            login = node.credentials_username.strip() or "login of the template"
            lines.append(f"Login changed: {node.name} ({login})")
        moved = moved or (old.x, old.y) != (node.x, node.y)
    lines += [f"Node removed: {n.name}" for n in before.nodes if n.id not in new_ids]
    lines += _link_changes(before, after)
    lines += _volume_changes(before, after, new_ids)
    lines += _forward_changes(before, after, pending, removing)
    if (before.mgmt_outbound, before.update_images_at_start) != (
        after.mgmt_outbound,
        after.update_images_at_start,
    ):
        lines.append("Lab settings edited")
    if moved:
        lines.append("Nodes moved")
    return lines


def save_summary(lines: list[str]) -> str:
    """Return ``Topology saved: 1 node, 1 link added`` from the lines of a save."""
    words: dict[str, list[str]] = {"added": [], "removed": [], "edited": []}
    for prefix, one, many, verb in _COUNTED:
        count = sum(1 for line in lines if line.startswith(f"{prefix}:"))
        if count:
            words[verb].append(f"{count} {one if count == 1 else many}")
    phrases = [f"{', '.join(items)} {verb}" for verb, items in words.items() if items]
    if not phrases and "Lab settings edited" in lines:
        phrases.append("lab settings edited")
    if not phrases and "Nodes moved" in lines:
        phrases.append("nodes moved")
    return f"Topology saved: {'; '.join(phrases)}" if phrases else "Topology saved: no change"


def _settings(node: NodeSpec) -> NodeSpec:
    """A node without what is not one of its settings: position, children, automatic address."""
    return replace(node, x=0.0, y=0.0, forwards=(), volumes=(), mgmt_ipv4=node.fixed_ipv4)


def _login(node: NodeSpec) -> tuple[str, str]:
    """The login of a node, as the save stores it: no password without a username."""
    username = node.credentials_username.strip()
    return username, node.credentials_password if username else ""


def _link_name(link: LinkSpec, topology: Topology) -> str:
    """Return ``r1:e1-1 to r2:e1-1``."""
    a = topology.node(link.a_node)
    b = topology.node(link.b_node)
    a_name = a.name if a else "?"
    b_name = b.name if b else "?"
    return f"{a_name}:{link.a_interface} to {b_name}:{link.b_interface}"


def _link_changes(before: Topology, after: Topology) -> list[str]:
    """Links added, removed, or edited (interfaces, label, MTU)."""
    old = {link.id: link for link in before.links}
    new_ids = {link.id for link in after.links}
    lines = []
    for link in after.links:
        stored = old.get(link.id)
        if stored is None:
            lines.append(f"Link added: {_link_name(link, after)}")
        elif (stored.a_interface, stored.b_interface, stored.label, stored.mtu) != (
            link.a_interface,
            link.b_interface,
            link.label,
            link.mtu,
        ):
            lines.append(f"Link edited: {_link_name(link, after)}")
    lines += [
        f"Link removed: {_link_name(link, before)}"
        for link in before.links
        if link.id not in new_ids
    ]
    return lines


def _volume_changes(before: Topology, after: Topology, node_ids: set) -> list[str]:
    """Volumes added to a node, or removed (their data goes)."""
    old = {volume.id: (node.name, volume.name) for node in before.nodes for volume in node.volumes}
    kept = {volume.id for node in after.nodes for volume in node.volumes}
    lines = [
        f"Volume added: {node.name}:{volume.name}"
        for node in after.nodes
        for volume in node.volumes
        if is_client_id(volume.id)
    ]
    lines += [
        f"Volume removed: {node}:{name}"
        for volume_id, (node, name) in old.items()
        if volume_id not in kept
    ]
    return lines


def _forward_name(node: NodeSpec, forward: ForwardSpec) -> str:
    """Return ``r1:22/tcp``."""
    return f"{node.name}:{forward.node_port}/{forward.protocol}"


def _forward_changes(
    before: Topology, after: Topology, pending: bool, removing: frozenset[int]
) -> list[str]:
    """Rules added or removed; the rules of a removed node go with it (not listed)."""
    suffix = " (pending)" if pending else ""
    node_ids = {node.id for node in after.nodes}
    kept = {forward.id for node in after.nodes for forward in node.forwards}
    lines = [
        f"Port forward added: {_forward_name(node, forward)}{suffix}"
        for node in after.nodes
        for forward in node.forwards
        if is_client_id(forward.id)
    ]
    lines += [
        f"Port forward removed: {_forward_name(node, forward)}{suffix}"
        for node in before.nodes
        if node.id in node_ids
        for forward in node.forwards
        if forward.id not in kept and forward.id not in removing
    ]
    return lines
