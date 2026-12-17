"""The lab map in NetMap.js data: ``map.json`` and ``map-state.json``.

``build`` returns what ``NetMap.load()`` takes: devices placed at their studio position, links
with the interface name at each end, and, when asked, the lab management network as one more
device linked to every node on it. ``state`` returns the live part only, for the polling of
the map page, which calls ``updateDevice`` / ``updateLink`` with it instead of reloading.

Ids: NetMap ids are strings. A node is ``node-<id>``, a link ``link-<id>``, the management
network ``mgmt`` and its link to a node ``mgmt-<node id>``, a stack instance group
``stack-<id>``, so no id of one kind can take the
id of another and the map page can find the row behind a NetMap event.

Live state: only while the lab is deployed (``Lab.is_deployed``) on a host that is not offline
(``Lab.host_unreachable``). A draft or stopped lab, or a lab whose host is offline,
shows its topology with every status ``unknown``.

Readiness: a running node whose Docker health is ``starting`` or
``unhealthy`` has the status ``booting`` (a NetMap custom status, amber, ``labmap.js``); the
hover rows say since when, and whether SSH answered. A booting node counts as up for its links.

Node menu: each node carries ``menu``, the actions of its right-click
menu as the server allows them for the user (``node_menu``); ``labmap.js`` only draws it.
"""

import math

from django.db import transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from apps.catalog.services.stack_definition import MEMBER_ICONS
from apps.core.templatetags.ui import local_datetime
from apps.labs.models import Lab, LabStack, Node
from apps.labs.services.readiness import ready_summary
from apps.operations.services.labs import RESTARTABLE, active_operation, is_automatic

#: NetMap status of a node runtime state (paused nodes are drawn as maintenance).
NODE_STATUS = {
    Node.RuntimeState.RUNNING: "up",
    Node.RuntimeState.EXITED: "down",
    Node.RuntimeState.PAUSED: "maintenance",
    Node.RuntimeState.CREATED: "unknown",
    Node.RuntimeState.UNKNOWN: "unknown",
}

#: NetMap status of a running node whose health is starting or unhealthy.
BOOTING = "booting"

#: NetMap status of the lab as a whole; transitions, draft and stopped are ``unknown``.
LAB_STATUS = {
    Lab.State.RUNNING: "up",
    Lab.State.DEGRADED: "degraded",
    Lab.State.PAUSED: "maintenance",
    Lab.State.FAILED: "down",
}

#: Lab states during which an operation runs: the map polls every 2 s, else every 15 s.
TRANSITION_STATES = frozenset(
    {Lab.State.DEPLOYING, Lab.State.PAUSING, Lab.State.RESUMING, Lab.State.STOPPING}
)
FAST_POLL_SECONDS = 2
SLOW_POLL_SECONDS = 15

#: Id of the management network device.
MGMT_ID = "mgmt"
#: Distance between the management network device and the topmost node, in canvas units.
MGMT_OFFSET_Y = 150


def device_id(node_id: int) -> str:
    """Return the NetMap id of a node."""
    return f"node-{node_id}"


#: Prefix of the NetMap id of a stack instance group: ``stack-<id>``.
GROUP_PREFIX = "stack-"


def group_id(instance_id: int) -> str:
    """Return the NetMap id of the group of a stack instance."""
    return f"{GROUP_PREFIX}{instance_id}"


#: Worst first: the status of a stack instance is the worst status of its members.
GROUP_STATUS_ORDER = ("down", BOOTING, "maintenance", "unknown", "up")


def group_status(statuses: list[str]) -> str:
    """Return the NetMap status of a stack instance: the worst status of its members (review
    2026-11-09), drawn as a ring on its folded icon like the status of a node."""
    for status in GROUP_STATUS_ORDER:
        if status in statuses:
            return status
    return "unknown"


def _members(nodes: list[Node]) -> dict[int, list[Node]]:
    """The nodes of each stack instance, by instance id."""
    members: dict[int, list[Node]] = {}
    for node in nodes:
        if node.stack_id is not None:
            members.setdefault(node.stack_id, []).append(node)
    return members


def stack_groups(lab: Lab, nodes: list[Node], statuses: dict[int, str]) -> list[dict]:
    """Return one collapsed NetMap group per stack instance of ``lab``.

    Collapsed, the instance is one icon named after it, ringed with the worst status of its
    members (``statuses``: by node id); a click opens its panel (labmap.js), whose Expand draws
    the members. Links between members are not drawn (they have none).
    """
    members = _members(nodes)
    return [
        {
            "id": group_id(instance.pk),
            "name": instance.name,
            "devices": [device_id(n.pk) for n in members[instance.pk]],
            "collapsible": True,
            "collapsed": True,
            "highlighted": True,
            "icon": instance.stack.map_icon,
            "status": group_status([statuses[n.pk] for n in members[instance.pk]]),
        }
        for instance in LabStack.objects.filter(lab=lab)
        .select_related("stack")
        .order_by("name", "id")
        if instance.pk in members
    ]


#: Largest coordinate kept: far beyond any canvas, refuses absurd values.
MAX_COORDINATE = 1_000_000


class LayoutError(ValueError):
    """The positions sent by the map are not valid."""


def save_positions(lab: Lab, positions: object) -> int:
    """Save the map positions ``{NetMap id: {"x", "y"}}`` of nodes of ``lab`` for everyone.

    The layout tidied on the map can be kept as the lab's own,
    the one the studio and every map show. Only ``x`` and ``y`` of the nodes change, in any lab
    state (positions are not deployed, nothing becomes pending). ``topology_version`` moves, as
    for any change of the stored topology: a studio opened before gets a conflict at its next
    save instead of writing the old positions back, or of a refusal of its forward change on a
    deployed lab. The management network device is not a node: ignored. Returns the number of
    nodes moved; raises ``LayoutError`` on an unknown node or a bad coordinate, before anything
    is written.
    """
    if not isinstance(positions, dict) or not positions:
        raise LayoutError("No position to save.")
    nodes = {device_id(node.pk): node for node in lab.nodes.all()}
    moved = []
    for key, at in positions.items():
        if key == MGMT_ID:
            continue
        node = nodes.get(key)
        if node is None:
            raise LayoutError(f"{key} is not a node of {lab.name}: reload the map.")
        try:
            x, y = float(at["x"]), float(at["y"])
        except TypeError, KeyError, ValueError:
            raise LayoutError(f"Bad position for {node.name}.") from None
        if not (math.isfinite(x) and math.isfinite(y)) or max(abs(x), abs(y)) > MAX_COORDINATE:
            raise LayoutError(f"Bad position for {node.name}.")
        node.x, node.y = round(x, 1), round(y, 1)
        moved.append(node)
    with transaction.atomic():
        # The lab row lock orders this write with the topology saves (their version check).
        Lab.objects.select_for_update().filter(pk=lab.pk).first()
        Node.objects.bulk_update(moved, ["x", "y"])
        Lab.objects.filter(pk=lab.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
    return len(moved)


def link_id(pk: int) -> str:
    """Return the NetMap id of a link."""
    return f"link-{pk}"


def mgmt_link_id(node_id: int) -> str:
    """Return the NetMap id of the link between a node and the management network."""
    return f"{MGMT_ID}-{node_id}"


def is_live(lab: Lab) -> bool:
    """True when the runtime states of the nodes of ``lab`` are worth showing."""
    return lab.is_deployed and not lab.host_unreachable


def menu_blocker(lab: Lab, busy: bool) -> str:
    """Return why the node actions of the map menu are refused now, or ``""``.

    The host offline first (the state of the lab is unknown), as the other entry
    points say it, then a lab that does not run (``RESTARTABLE``), then an operation in
    progress. The text ends the label of each disabled action.
    """
    if lab.host_unreachable:
        return f"Host {lab.host.name} is offline"
    if lab.state not in RESTARTABLE:
        return "the lab is not running"
    if busy:
        return "an operation is in progress"
    return ""


def menu_blockers(lab: Lab) -> tuple[str, str]:
    """Return the blocker of Extract configuration and the one of Stop, Start and Restart:
    those cancel an automatic run after a start ("Enable management services", the first
    provisioning)."""
    current = active_operation(lab)
    busy = current is not None
    return menu_blocker(lab, busy), menu_blocker(lab, busy and not is_automatic(current))


def node_menu(
    lab: Lab, node: Node, blocker: str, can_write: bool, node_blocker: str | None = None
) -> list[dict]:
    """Return the actions of the right-click menu of ``node``, none without write access.

    Stop and Restart of a running node, Start of a node stopped from NetStudio, Restart of a
    node that stopped on its own, then Extract configuration for a template
    that extracts; each opens its dialog with the node chosen (``url``). While ``blocker`` is
    set (``menu_blocker``), Stop, Restart and Extract are shown disabled with the reason, as on
    the node panel (``map_node.html``). ``node_blocker`` (default ``blocker``) is the one of
    Stop, Start and Restart, which cancel an automatic run. Each item is ``{id, label, url,
    disabled, title}``.
    """
    if not can_write:
        return []
    if node_blocker is None:
        node_blocker = blocker

    def item(key: str, label: str, url_name: str, blocker: str = blocker) -> dict:
        if blocker:
            return {
                "id": key,
                "label": f"{label} ({blocker})",
                "url": None,
                "disabled": True,
                "title": blocker,
            }
        url = f"{reverse(url_name, args=[lab.pk])}?node={node.pk}"
        return {"id": key, "label": f"{label}…", "url": url, "disabled": False, "title": ""}

    items = []
    if node_blocker:
        items.append(item("stop", "Stop", "labs:stop-node", node_blocker))
        items.append(item("restart", "Restart", "labs:restart-node", node_blocker))
    elif node.is_held_stopped:
        items.append(item("start", "Start", "labs:start-node", node_blocker))
    else:
        if node.runtime_state == Node.RuntimeState.RUNNING:
            items.append(item("stop", "Stop", "labs:stop-node", node_blocker))
        items.append(item("restart", "Restart", "labs:restart-node", node_blocker))
    if node.template.config_extraction:
        items.append(item("extract", "Extract configuration", "labs:configs-extract"))
    return items


def lab_key(state: str, busy: bool, ready: dict | None) -> str:
    """Return what the head of the lab page and the map legend show of the lab, as one string:
    the map page asks them to redraw (``lab-state``) only when it changes."""
    if not ready:
        return f"{state}.{int(busy)}."
    stopped = ",".join(ready.get("stopped", []))
    return f"{state}.{int(busy)}.{ready['ready']}-{ready['total']}-{stopped}"


#: Legend dot of the lab status while its nodes are live (``LAB_STATUS``), else grey.
STATUS_DOT = {
    "up": "dot-green",
    "down": "dot-rose",
    "degraded": "dot-amber",
    "maintenance": "dot-amber",
}


def legend_state(lab: Lab, ready: dict | None) -> dict:
    """Return the first item of the map legend: ``{dot, text}``.

    "Lab running, 3 / 5 nodes ready" while live, else why there is no live state.
    """
    if not is_live(lab):
        if lab.host_unreachable:
            return {"dot": "dot-gray", "text": "No live state while the host is offline"}
        reason = f"the lab is {lab.get_state_display().lower()}"
        return {"dot": "dot-gray", "text": f"No live state while {reason}"}
    text = f"Lab {lab.get_state_display().lower()}"
    if ready:
        text += f", {ready['ready']} / {ready['total']} nodes ready"
        if ready.get("stopped"):
            text += f", {', '.join(ready['stopped'])} stopped"
    return {"dot": STATUS_DOT.get(LAB_STATUS.get(lab.state, ""), "dot-gray"), "text": text}


def build(lab: Lab, with_mgmt: bool = False, can_write: bool = False) -> dict:
    """Return the NetMap data of ``lab``, with its management network if asked.

    ``can_write``: the user may act on the nodes, their ``menu`` lists the actions.
    """
    live = is_live(lab)
    nodes = list(lab.nodes.select_related("template", "stack__stack").order_by("name", "id"))
    statuses = {node.pk: node_status(node, live) for node in nodes}
    blocker, node_blocker = menu_blockers(lab) if can_write else ("", "")
    devices = [
        {
            **_device(node, statuses[node.pk]),
            "menu": node_menu(lab, node, blocker, can_write, node_blocker),
        }
        for node in nodes
    ]
    links = [
        {
            "id": link_id(link.pk),
            "source": {"device": device_id(link.a_node_id), "interface": link.a_interface},
            "target": {"device": device_id(link.b_node_id), "interface": link.b_interface},
            "status": link_status(statuses[link.a_node_id], statuses[link.b_node_id]),
        }
        for link in lab.links.order_by("id")
    ]
    data = {
        "metadata": {
            "name": lab.name,
            "description": lab.description,
            "topology_version": lab.topology_version,
            "layout": lab.layout or {},
        },
        "devices": devices,
        "links": links,
        "groups": stack_groups(lab, nodes, statuses),
    }
    if with_mgmt:
        _add_mgmt(data, lab, nodes)
    return data


def state(lab: Lab, can_write: bool = False) -> dict:
    """Return the live state of ``lab`` for ``updateDevice`` / ``updateLink``.

    ``topology_version`` tells the page when the topology itself changed (a save from the
    studio), so that it reloads ``map.json`` instead of updating in place. Each device carries
    its hover rows (``tooltip``) and its ``menu`` too, so the hover and the right-click menu
    stay live. ``busy``: an operation is in progress (a node restart keeps the lab state); the
    map polls fast until it ends. ``key`` (``lab_key``) changes with what the page
    head and the legend show: the page asks them to redraw (``lab-state``) when it moves.
    """
    live = is_live(lab)
    unreachable = lab.host_unreachable
    nodes = list(lab.nodes.select_related("template", "stack__stack").order_by("name", "id"))
    statuses = {node.pk: node_status(node, live) for node in nodes}
    summary = ready_summary(lab, nodes) if live else None
    busy = active_operation(lab) is not None
    lab_state = "unknown" if unreachable else lab.state
    blocker, node_blocker = menu_blockers(lab) if can_write else ("", "")
    fast = busy or lab.state in TRANSITION_STATES
    return {
        "lab": {
            "state": lab_state,
            "state_label": "Unknown" if unreachable else lab.get_state_display(),
            "status": "unknown" if unreachable else LAB_STATUS.get(lab.state, "unknown"),
            "live": live,
            "busy": busy,
            "key": lab_key(lab_state, busy, summary),
            "topology_version": lab.topology_version,
            "poll_seconds": FAST_POLL_SECONDS if fast else SLOW_POLL_SECONDS,
            # "3 / 5 nodes ready" while a node of a running lab is not ready, else null.
            "ready": summary,
        },
        "devices": [
            {
                "id": device_id(node.pk),
                "status": statuses[node.pk],
                "managementIp": node.mgmt_ipv4 or None,
                "state": node.runtime_state if live else None,
                "health": node.health if live else None,
                "sshReady": node.ssh_ready if live else None,
                "ready": node.is_ready if live else None,
                "tooltip": _device(node, statuses[node.pk])["tooltip"],
                "menu": node_menu(lab, node, blocker, can_write, node_blocker),
            }
            for node in nodes
        ],
        "links": [
            {
                "id": link_id(link.pk),
                "status": link_status(statuses[link.a_node_id], statuses[link.b_node_id]),
            }
            for link in lab.links.order_by("id")
        ],
        "groups": [
            {
                "id": group_id(instance_id),
                "status": group_status([statuses[n.pk] for n in members]),
            }
            for instance_id, members in sorted(_members(nodes).items())
        ],
    }


def node_status(node: Node, live: bool) -> str:
    """Return the NetMap status of ``node``: its runtime state while the lab is deployed."""
    if not live:
        return "unknown"
    if node.is_held_stopped:
        # Stopped from NetStudio: on purpose, grey like a paused node, not down.
        return "maintenance"
    if node.is_booting:
        return BOOTING
    return NODE_STATUS.get(node.runtime_state, "unknown")


def link_status(a: str, b: str) -> str:
    """Return the NetMap status of a link from the status of its two nodes.

    Down when one end is down, maintenance when one end is paused, up when both are up,
    unknown otherwise (no live state, or a node not reported yet). A booting node is up.
    """
    ends = {"up" if end == BOOTING else end for end in (a, b)}
    if "down" in ends:
        return "down"
    if "maintenance" in ends:
        return "maintenance"
    if ends == {"up"}:
        return "up"
    return "unknown"


def device_type(node: Node) -> str:
    """Return the NetMap icon of a node: its own ``icon``, else ``default_type``."""
    if node.icon:
        return node.icon
    stack = node.stack.stack if node.stack_id is not None else None
    return default_type(node.template, stack, node.stack_member)


def default_type(template, stack=None, member_key: str = "") -> str:
    """Return the NetMap icon of a node without its own icon: the ``icon`` of its stack member
    (``stack``, ``member_key``), else its template's (the template custom icon when it has
    one); the studio sends it per stack member (``studio.stack_data``)."""
    if stack is not None:
        member = stack.member(member_key)
        icon = MEMBER_ICONS.get(member.get("icon", "")) if member else None
        if icon:
            return icon
    return template.map_icon if template is not None else "unknown"


def default_vendor(template, stack=None, member_key: str = "") -> str:
    """Return the vendor shown on the hover: the stack's for its web member, else the
    template's."""
    if stack is not None and member_key == stack.web:
        return stack.vendor
    return template.vendor if template is not None else ""


def _vendor(node: Node) -> str:
    """Return the vendor shown on the hover of ``node`` (``default_vendor``)."""
    stack = node.stack.stack if node.stack_id is not None else None
    return default_vendor(node.template, stack, node.stack_member)


def _device(node: Node, status: str) -> dict:
    """Return one node as a NetMap device, with the rows shown on hover."""
    template = node.template
    rows = [
        {"key": "Template", "value": template.name},
        {"key": "Image", "value": node.image_reference},
        {"key": "Management IP", "value": _mgmt_text(node)},
        {"key": "State", "value": "stopped" if node.is_held_stopped else status, "isStatus": True},
    ]
    if status == BOOTING and node.health_since:
        rows.append({"key": "Booting since", "value": local_datetime(node.health_since)})
    if status in ("up", BOOTING):
        rows.extend(_ssh_rows(node))
    if node.label:
        rows.insert(0, {"key": "Label", "value": node.label})
    return {
        "id": device_id(node.pk),
        "name": node.name,
        "type": device_type(node),
        "status": status,
        "position": {"x": node.x, "y": node.y},
        "vendor": _vendor(node),
        "model": template.name,
        "managementIp": node.mgmt_ipv4 or None,
        "tooltip": {"title": node.name, "rows": rows},
    }


def _ssh_rows(node: Node) -> list[dict[str, str]]:
    """Return the SSH hover row of a running node: what the last probe found (none if none)."""
    if node.ssh_ready is None:
        return []
    when = local_datetime(node.ssh_checked_at)
    if node.ssh_ready:
        return [{"key": "SSH", "value": f"ready (checked {when})"}]
    if node.is_app:
        return [{"key": "SSH", "value": f"no answer (checked {when})"}]
    return [{"key": "SSH", "value": f"no answer yet (checked {when})"}]


def _mgmt_text(node: Node) -> str:
    """Return the management address shown on hover."""
    if not node.mgmt_on:
        return "off the management network"
    return node.mgmt_ipv4 or "automatic (allocated at start)"


def _add_mgmt(data: dict, lab: Lab, nodes: list[Node]) -> None:
    """Add the management network: one device above the nodes, a dashed link to each node on it.

    Each link carries the node's management address as its interface label. Nothing is
    added when no node is on the network.
    """
    on_network = [node for node in nodes if node.mgmt_on]
    if not on_network:
        return
    xs = [node.x for node in nodes]
    ys = [node.y for node in nodes]
    name = f"mgmt {lab.mgmt_subnet}" if lab.mgmt_subnet else "mgmt"
    data["devices"].append(
        {
            "id": MGMT_ID,
            "name": name,
            "type": "switch",
            "status": "unknown",
            "position": {"x": (min(xs) + max(xs)) / 2, "y": min(ys) - MGMT_OFFSET_Y},
            "tooltip": {
                "title": "Management network",
                "rows": _mgmt_rows(lab),
            },
        }
    )
    for node in on_network:
        data["links"].append(
            {
                "id": mgmt_link_id(node.pk),
                "source": {"device": device_id(node.pk), "interface": node.mgmt_ipv4 or "auto"},
                "target": {"device": MGMT_ID},
                "status": "unknown",
                "dashed": True,
            }
        )


def _mgmt_rows(lab: Lab) -> list[dict[str, str]]:
    """Return the tooltip rows of the management network of ``lab``."""
    rows = [{"key": "Subnet", "value": lab.mgmt_subnet or "allocated at first start"}]
    if lab.is_external_mgmt:
        rows.append({"key": "Network", "value": f"{lab.mgmt_external.docker_network} (external)"})
        rows.append({"key": "Isolation", "value": "not isolated"})
    else:
        rows.append({"key": "Outbound access", "value": "on" if lab.mgmt_outbound else "off"})
    return rows
