"""Stack instances on the lab pages: members, tool address, ordering.

One place for what the map panel, the Nodes tab, the Access tab and the node panel show of an
instance:

- ``ordered_members``: the members of an instance in the order of its definition snapshot;
- ``tool_forward``: the forward of the web member that is the address of the tool, the same
  choice everywhere: not pending removal, deployed before pending, then by port;
- ``tool_address``: that forward as a URL when its description says HTTPS or HTTP (the Prelude
  tools serve HTTPS on 4030, 4040, 4060), else the access string of any rule;
- ``forward_access``: the access string of any rule, the tool address for a web member's;
- ``grouped_by_stack``: the Nodes tab order, plain nodes then each instance under a header.
"""

from django.db.models import Case, IntegerField, Value, When

from apps.labs.models import LabStack, Node, PortForward
from apps.labs.services.forwards import rule_access


def ordered_members(instance: LabStack, members: list[Node] | None = None) -> list[Node]:
    """Return the members of ``instance`` in the order of its definition snapshot."""
    if members is None:
        members = list(instance.members.select_related("template").order_by("name"))
    order = {key: index for index, key in enumerate(instance.member_keys)}
    return sorted(members, key=lambda node: (order.get(node.stack_member, len(order)), node.name))


def is_web(node: Node) -> bool:
    """True for the web member of its instance: its forward is the tool address."""
    return node.stack_id is not None and node.stack_member == node.stack.web


def tool_forward(instance: LabStack) -> PortForward | None:
    """Return the forward that is the address of the tool, or None (no web member or rule)."""
    if not instance.web:
        return None
    rules = (
        PortForward.objects.filter(node__stack=instance, node__stack_member=instance.web)
        .exclude(status=PortForward.Status.PENDING_REMOVE)
        .select_related("node__template", "node__stack")
        .annotate(
            pending=Case(
                When(status=PortForward.Status.DEPLOYED, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("pending", "node_port", "protocol", "id")
    )
    return rules.first()


def tool_address(forward: PortForward, address: str) -> str:
    """Return the address of a tool: a URL when its forward is a web app (``web``, issue #4) or
    says HTTPS or HTTP, else the rule's."""
    if forward.protocol == PortForward.Protocol.TCP and forward.web != PortForward.Web.NONE:
        return f"{forward.web}://{address}:{forward.host_port}"
    words = forward.description.upper().split()
    if forward.protocol == PortForward.Protocol.TCP and "HTTPS" in words:
        return f"https://{address}:{forward.host_port}"
    if forward.protocol == PortForward.Protocol.TCP and "HTTP" in words:
        return f"http://{address}:{forward.host_port}"
    return rule_access(forward, address)


def tool_link(forward: PortForward, address: str) -> str:
    """Return the link of the Open the tool button: the gateway address of the forward once it
    is published (issue #4), else ``tool_address`` (the host and port)."""
    from apps.gateway.services.display import PUBLISHED, lab_gateways  # gateway imports labs

    shown = lab_gateways(forward.lab).get(forward.pk)
    if shown is not None and shown.url and shown.state == PUBLISHED:
        return shown.url
    return tool_address(forward, address)


def forward_access(forward: PortForward, address: str) -> str:
    """Return the access string of ``forward``: the tool address for a web member's rule."""
    if is_web(forward.node):
        return tool_address(forward, address)
    return rule_access(forward, address)


def grouped_by_stack(nodes: list[Node], address: str) -> list[Node]:
    """Order the nodes of the Nodes tab: plain nodes, then each instance by name.

    The members of an instance follow its definition order; the first carries
    ``stack_header`` (the instance, its tool address, the web member without a forward),
    drawn as a header row.
    """
    plain = [node for node in nodes if node.stack_id is None]
    instances: dict[int, list[Node]] = {}
    for node in nodes:
        if node.stack_id is not None:
            instances.setdefault(node.stack_id, []).append(node)
    ordered = list(plain)
    for members in sorted(instances.values(), key=lambda group: group[0].stack.name):
        instance = members[0].stack
        members = ordered_members(instance, members)
        forward = tool_forward(instance)
        members[0].stack_header = {
            "instance": instance,
            "tool_address": tool_link(forward, address) if forward else "",
        }
        ordered += members
    return ordered
