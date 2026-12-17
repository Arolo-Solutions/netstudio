"""Side panels of the lab map: node, link and management network.

The map page loads them into its side panel through HTMX on NetMap click events (NetMap's
``htmx`` option): ``GET /labs/<id>/map/panel`` with the ``event`` and its JSON ``detail``, as
NetMap sends them. The node context menu asks for the same panel with ``?device=<NetMap id>``,
a link with ``?link=<NetMap id>``, and a click on a collapsed stack instance
(``labmap.js``) with ``?group=stack-<id>``. The ids are those of ``labs.services.netmap``.

``GET /labs/<id>/map/legend``: the first item of the legend (lab state, nodes ready), drawn
again when the map poll sees the lab change (``lab-state``).

Opened directly (not HTMX), the URLs go to the Map tab of the lab page.
"""

import json

from django.db.models import Count, Max
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.hosts.models import Host
from apps.labs.models import Node, NodeVolume, PortForward
from apps.labs.services import netmap
from apps.labs.services.access import Access, satisfies
from apps.labs.services.apply_now import APPLYABLE
from apps.labs.services.forwards import forward_label
from apps.labs.services.readiness import ready_summary
from apps.labs.services.stacks import forward_access, ordered_members, tool_forward, tool_link
from apps.labs.views.common import gateway, lab_url
from apps.labs.views.configs_tab import extract_blocker
from apps.operations.services import provision as provisioning
from apps.operations.services.labs import RESTARTABLE, active_operation, is_automatic
from apps.terminals.models import TerminalSession
from apps.terminals.services.captures import capture_blocker
from apps.terminals.services.sessions import console_method, node_blocker

#: NetMap events whose detail names the clicked element.
EVENT_KINDS = {"device:click": "device", "link:click": "link", "group:click": "group"}


def clicked_element(params: QueryDict) -> tuple[str, str]:
    """Return ``(kind, NetMap id)`` of the element a panel is asked for, or raise ``Http404``.

    ``?device=`` or ``?link=`` first; else the ``event`` and ``detail`` sent by NetMap's
    ``htmx`` option (``detail`` is the JSON of the event payload: ``{"device": {"id": ...}}``).
    """
    for kind in ("device", "link", "group"):
        if params.get(kind):
            return kind, params[kind]
    kind = EVENT_KINDS.get(params.get("event", ""))
    if kind is None:
        raise Http404("No map element in the request.")
    try:
        detail = json.loads(params.get("detail", ""))
        element_id = detail[kind]["id"]
    except ValueError, TypeError, KeyError:
        raise Http404("No map element in the request.") from None
    if not isinstance(element_id, str) or not element_id:
        raise Http404("No map element in the request.")
    return kind, element_id


def _row_id(value: str, prefix: str) -> int:
    """Return the row id in a NetMap id ``<prefix>-<id>``, or raise ``Http404``."""
    head, _, tail = value.partition("-")
    if head != prefix or not tail.isdigit():
        raise Http404("Unknown map element.")
    return int(tail)


class MapPanelView(LabAccessMixin, View):
    """``GET /labs/<id>/map/panel``: the side panel of a node, a link or the management network."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the panel of the clicked element; outside HTMX, go to the Map tab."""
        if not is_htmx(request):
            return vary_on_htmx(redirect(lab_url(self.lab, "map")))
        kind, element_id = clicked_element(request.GET)
        if kind == "group":
            template, context = "lab/partials/map_stack.html", self.stack_context(element_id)
        elif kind == "device" and element_id == netmap.MGMT_ID:
            template, context = "lab/partials/map_mgmt.html", self.mgmt_context()
        elif kind == "device":
            template, context = "lab/partials/map_node.html", self.node_context(element_id)
        elif element_id.startswith(f"{netmap.MGMT_ID}-"):
            template, context = (
                "lab/partials/map_mgmt_link.html",
                self.mgmt_link_context(element_id),
            )
        else:
            template, context = "lab/partials/map_link.html", self.link_context(element_id)
        context.update(
            lab=self.lab, can_write=satisfies(self.lab_access, Access.WRITE), applyable=APPLYABLE
        )
        return vary_on_htmx(render(request, template, context))

    def node_context(self, element_id: str) -> dict:
        """Return the node, its forwards with their access strings, volumes and configs."""
        nodes = self.lab.nodes.select_related("template", "startup_version", "stack").annotate(
            config_count=Count("configs"), latest_version=Max("configs__version")
        )
        node = get_object_or_404(nodes, pk=_row_id(element_id, "node"))
        address = self.lab.host.shown_address
        forwards = [
            {
                "rule": forward,
                "access": forward_access(forward, address),
                "label": forward_label(forward),
            }
            for forward in node.port_forwards.select_related("node__template", "node__stack")
            .prefetch_related("node__template__services")
            .order_by("node_port", "protocol")
        ]
        volumes = node.volumes.exclude(status=NodeVolume.Status.REMOVE_PENDING).order_by("name")
        latest = node.configs.order_by("-version").first()
        current = active_operation(self.lab)
        busy = current is not None
        host_online = self.lab.host.status == Host.Status.ONLINE
        # Start, Stop and Restart cancel an automatic run after a start (Extract waits).
        blocks_restart = busy and not is_automatic(current)
        return {
            "node": node,
            "busy": busy,
            "host_online": host_online,
            "restartable": self.lab.state in RESTARTABLE and not blocks_restart and host_online,
            "extract_blocker": extract_blocker(self.lab, busy, host_online),
            "forwards": forwards,
            "pending_add": PortForward.Status.PENDING_ADD,
            "pending_remove": PortForward.Status.PENDING_REMOVE,
            "volumes": list(volumes) if node.is_app else [],
            "latest_config": latest,
            "boots_with": _boots_with(node),
            "terminal_blocker": node_blocker(self.lab, node),
            "console_method": console_method(node),
            "console_blocker": node_blocker(self.lab, node, console=True),
        }

    def stack_context(self, element_id: str) -> dict:
        """Return a stack instance: its members and states, the tool address, the login.
        The actions of a member are in its own panel."""
        instance = get_object_or_404(
            self.lab.stacks.select_related("stack"), pk=_row_id(element_id, "stack")
        )
        members = ordered_members(instance)
        tool = tool_forward(instance)
        web = next((node for node in members if node.stack_member == instance.web), None)
        return {
            "instance": instance,
            "group_id": element_id,
            "members": members,
            "tool_access": tool_link(tool, self.lab.host.shown_address) if tool else "",
            "tool_pending": tool is not None and tool.status == PortForward.Status.PENDING_ADD,
            "web_member": web,
            "prov": provisioning.panel(instance, satisfies(self.lab_access, Access.WRITE)),
        }

    def link_context(self, element_id: str) -> dict:
        """Return the link and its two ends, each with its packet capture: why none
        can start, can start, the one running there, and the pcaps kept of the two ends."""
        links = self.lab.links.select_related("a_node", "b_node")
        link = get_object_or_404(links, pk=_row_id(element_id, "link"))
        pairs = [(link.a_node, link.a_interface), (link.b_node, link.b_interface)]
        sessions = list(
            TerminalSession.objects.filter(
                lab=self.lab,
                method=TerminalSession.Method.CAPTURE,
                node__in=[node for node, _ in pairs],
            )
            .select_related("node", "user")
            .order_by("-created_at")
        )
        ends = []
        for node, interface in pairs:
            mine = [
                s for s in sessions if s.node_id == node.pk and s.capture_interface == interface
            ]
            ends.append(
                {
                    "node": node,
                    "interface": interface,
                    "blocker": capture_blocker(self.lab, node),
                    "live": next((s for s in mine if s.is_live), None),
                }
            )
        kept = [
            s
            for s in sessions
            if s.pcap and any(s.node_id == n.pk and s.capture_interface == i for n, i in pairs)
        ]
        return {"link": link, "ends": ends, "captures": kept[:10]}

    def mgmt_link_context(self, element_id: str) -> dict:
        """Return the node of a management network link."""
        node_id = element_id.removeprefix(f"{netmap.MGMT_ID}-")
        if not node_id.isdigit():
            raise Http404("Unknown map element.")
        node = get_object_or_404(self.lab.nodes.filter(mgmt_on=True), pk=int(node_id))
        return {"node": node}

    def mgmt_context(self) -> dict:
        """Return the management network settings and the nodes on it or not."""
        nodes = list(self.lab.nodes.select_related("template").order_by("name"))
        return {
            "gateway": gateway(self.lab),
            "on_network": [node for node in nodes if node.mgmt_on],
            "off_network": [node for node in nodes if not node.mgmt_on],
        }


class MapLegendView(LabAccessMixin, View):
    """``GET /labs/<id>/map/legend``: the lab state item of the map legend, and the
    state badge of the full-screen map out of band."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the legend item; outside HTMX, go to the Map tab."""
        if not is_htmx(request):
            return vary_on_htmx(redirect(lab_url(self.lab, "map")))
        ready = ready_summary(self.lab) if netmap.is_live(self.lab) else None
        context = {"lab": self.lab, "legend": netmap.legend_state(self.lab, ready), "oob": True}
        return vary_on_htmx(render(request, "lab/partials/map_legend_state.html", context))


def _boots_with(node: Node) -> str:
    """Return the configuration ``node`` starts with at the next start."""
    if node.startup_choice == Node.StartupChoice.VERSION and node.startup_version:
        return f"v{node.startup_version.version}"
    if node.startup_choice == Node.StartupChoice.LATEST and node.latest_version:
        return f"v{node.latest_version}"
    return ""
