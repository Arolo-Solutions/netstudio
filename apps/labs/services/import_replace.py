"""Map an imported topology onto the lab it replaces.

The import payload has client ids only (``new-...``): saved as it is on an existing lab it would
delete every node, with its saved configurations, files, forwards and volume data. A node of the
file named like a node of the lab takes the row id of that node, so the save updates it; a rule
with the same node port and protocol takes the row id and the host port of the existing rule; a
volume with the same name takes the row id of the existing volume (its data is kept). Links
follow their nodes; a link between the same two interfaces takes the row id of the existing one,
so an unchanged file shows no change (Import of the lab menu). What the file
does not name is deleted by the save. An instance of the file (``stack_files``) with the name
and the stack of an instance of the lab is that instance: it keeps its row, so its secrets and
its provisioning state. A member the file writes as a plain node (an Export older than the
instance labels) stays a member of its instance: the instance is kept while the file has its
members. An instance of the lab the file has neither way is deleted with its members.
"""

from collections.abc import Iterable
from typing import Any

from apps.labs.models import Lab, LabStack, NodeVolume, PortForward


def map_onto(payload: dict[str, Any], lab: Lab, configured: Iterable[str] = ()) -> list[str]:
    """Give the nodes, rules and volumes of ``payload`` the row ids of the same ones of ``lab``
    (in place); return the names of the nodes of ``lab`` the payload does not have.

    ``configured``: the names of the nodes the file gives a ``startup-config`` (it becomes
    their latest version); the others keep their startup choice."""
    configured = set(configured)
    # The file has no drawing and no lab settings: the lab keeps its own.
    payload["layout"] = lab.layout
    payload["lab"] = {
        "mgmt_outbound": lab.mgmt_outbound,
        "update_images_at_start": lab.update_images_at_start,
    }
    nodes = {
        node.name: node
        for node in lab.nodes.select_related("stack__stack").prefetch_related(
            "port_forwards", "volumes"
        )
    }
    ids: dict[Any, int] = {}
    stored = {
        (instance.name, instance.stack.slug): instance
        for instance in LabStack.objects.filter(lab=lab).select_related("stack")
    }
    file_stacks = payload.get("stacks", [])
    instance_ids: dict[Any, int] = {}
    for item in file_stacks:
        instance = stored.get((item["name"], item["stack"]))
        if instance is not None:
            instance_ids[item["id"]] = instance.pk
            item["id"] = instance.pk
    instances = {}
    for spec in payload.get("nodes", []):
        if spec.get("stack") in instance_ids:
            spec["stack"] = instance_ids[spec["stack"]]
        node = nodes.get(spec["name"])
        if node is None:
            continue
        ids[spec["id"]] = node.pk
        spec["id"] = node.pk
        _keep_node_fields(spec, node, configured=spec["name"] in configured)
        if node.stack is not None and spec.get("stack") is None:
            # A member written as a plain node stays in its instance (a node cannot join or
            # leave one), and so does the instance.
            spec["stack"], spec["stack_member"] = node.stack_id, node.stack_member
            instances[node.stack_id] = node.stack
        rules = {
            (rule.node_port, rule.protocol): rule
            for rule in node.port_forwards.all()
            if rule.status != PortForward.Status.PENDING_REMOVE
        }
        for forward in spec.get("forwards", []):
            rule = rules.pop((_port(forward.get("node_port")), forward.get("protocol")), None)
            if rule is not None:
                forward["id"] = rule.pk
                forward["host_port"] = rule.host_port
                # The Export writes no rule description: an empty one keeps the lab's.
                forward["description"] = forward.get("description") or rule.description
        volumes = {
            volume.name: volume
            for volume in node.volumes.all()
            if volume.status != NodeVolume.Status.REMOVE_PENDING
        }
        for item in spec.get("volumes", []):
            volume = volumes.pop(item.get("name"), None)
            if volume is not None:
                item["id"] = volume.pk
    links = {
        _ends(link.a_node_id, link.a_interface, link.b_node_id, link.b_interface): link.pk
        for link in lab.links.all()
    }
    for link in payload.get("links", []):
        for end in ("a_node", "b_node"):
            if link.get(end) in ids:
                link[end] = ids[link[end]]
        key = _ends(
            link.get("a_node"), link.get("a_interface"), link.get("b_node"), link.get("b_interface")
        )
        if key in links:
            link["id"] = links.pop(key)
    listed = {item["id"] for item in file_stacks}
    payload["stacks"] = file_stacks + [
        {"id": instance.pk, "stack": instance.stack.slug, "name": instance.name}
        for instance in sorted(instances.values(), key=lambda instance: instance.name)
        if instance.pk not in listed
    ]
    named = {spec["name"] for spec in payload.get("nodes", [])}
    return sorted(name for name in nodes if name not in named)


def _port(value) -> int | None:
    """The node port of a payload rule as a number (the file gives one)."""
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _ends(a_node, a_interface, b_node, b_interface) -> frozenset:
    """The two ends of a link, in any order: ``{(node id, interface), ...}``."""
    return frozenset({(a_node, a_interface), (b_node, b_interface)})


def _keep_node_fields(spec: dict[str, Any], node, *, configured: bool) -> None:
    """Keep what the Export of ``node`` does not write: its place on the map, its label, its
    icon, its license, its startup choice when the file gives no ``startup-config``
    (``configured``), and an automatic address (the Export writes every address as
    ``mgmt-ipv4``)."""
    spec["x"], spec["y"] = node.x, node.y
    if not spec.get("label"):
        spec["label"] = node.label
    if not spec.get("icon"):
        spec["icon"] = node.icon
    if spec.get("license") is None and node.license_encrypted:
        # A file name alone keeps the stored license: the Export never writes its text.
        spec["license"] = {"filename": node.license_filename or "license"}
    if not configured:
        spec["startup_choice"] = node.startup_choice
        spec["startup_version"] = node.startup_version_id
    if node.mgmt_mode == node.MgmtMode.AUTO and spec.get("mgmt_ipv4") == node.mgmt_ipv4:
        spec["mgmt_mode"] = node.MgmtMode.AUTO
