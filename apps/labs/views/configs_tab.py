"""Context of the Configurations tab of the lab page.

Kept apart from ``common.py`` so that ``configs.py`` (the actions of the tab) and ``common.py``
(the lab page) can both use it without importing each other.
"""

from django.db.models import Count, Max

from apps.gitsync.views.context import bar_context, lab_remote
from apps.labs.forms import startup_options
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.services.configs import diff_lines
from apps.labs.services.console_text import config_warning
from apps.operations.services.labs import EXTRACTABLE


def config_nodes(lab: Lab) -> list[Node]:
    """Return the routers and firewalls of ``lab`` (apps have no configuration), by name.

    Every router and firewall is listed, whether or not its kind extracts (``cisco_xrd``: its
    versions come from an upload or Git). Each node carries ``version_count``,
    ``latest_version`` and ``boots_with`` (``v3`` or ``""`` for the template default).
    """
    nodes = list(
        lab.nodes.with_configs()
        .select_related("template", "startup_version")
        .annotate(version_count=Count("configs"), latest_version=Max("configs__version"))
        .order_by("name")
    )
    for node in nodes:
        node.boots_with = boots_with(node)
    return nodes


def extract_blocker(lab: Lab, busy: bool, host_online: bool) -> str:
    """Return why configurations cannot be extracted now, or ``""`` when they can.

    The text is the tooltip of the disabled Extract buttons; the service checks it again.
    """
    if lab.state not in EXTRACTABLE:
        return "Only a running or degraded lab extracts configurations"
    if not host_online:
        return f"Host {lab.host.name} is {lab.host.get_status_display().lower()}"
    if busy:
        return "Wait for the operation in progress to end"
    return ""


def boots_with(node: Node) -> str:
    """Return ``vN`` for the saved version ``node`` boots with, ``""`` for the template default.

    ``node`` must carry ``latest_version`` (``config_nodes``).
    """
    if node.startup_choice == Node.StartupChoice.VERSION and node.startup_version:
        return f"v{node.startup_version.version}"
    if node.startup_choice == Node.StartupChoice.LATEST and node.latest_version:
        return f"v{node.latest_version}"
    return ""


def startup_value(node: Node) -> str:
    """Return the selected value of the boot select of ``node``."""
    if node.startup_choice == Node.StartupChoice.VERSION and node.startup_version_id:
        return str(node.startup_version_id)
    if node.startup_choice == Node.StartupChoice.TEMPLATE:
        return "template"
    return "latest"


def compare_context(
    versions: list[NodeConfig], old: NodeConfig | None = None, new: NodeConfig | None = None
) -> dict:
    """Return the Compare panel: two versions (by default the two latest) and their diff."""
    if new is None and versions:
        new = versions[0]
    if old is None and len(versions) > 1:
        old = versions[1]
    lines = diff_lines(old, new) if old is not None and new is not None else []
    return {"versions": versions, "old": old, "new": new, "diff": lines}


def configs_context(lab: Lab, node_name: str = "", can_write: bool = False) -> dict:
    """Return the context of the Configurations tab, on node ``node_name`` (else the first).

    ``can_write`` shows the Git actions of the bar to users with write access.
    """
    nodes = config_nodes(lab)
    node = next((item for item in nodes if item.name == node_name), nodes[0] if nodes else None)
    context = {"cfg_nodes": nodes, "cfg_node": node}
    remote = lab_remote(lab)
    if remote is not None:
        # Git bar and node badges; the bar fetches once loaded.
        context.update(bar_context(lab, remote, can_write, nodes))
        context["auto_fetch"] = True
    if node is None:
        return context
    versions = list(
        NodeConfig.objects.filter(node=node).select_related("created_by").order_by("-version")
    )
    for config in versions:
        # Non-ASCII for a VM-based kind: the row warns, offers a copy.
        config.node = node
        config.console_warning = config_warning(config)
        # The version the node boots with at the next start (said on its row).
        config.boots_next = node.boots_with == f"v{config.version}"
    context.update(
        {
            "cfg_versions": versions,
            "startup_options": startup_options(node, versions),
            "startup_value": startup_value(node),
            "has_versions": any(item.version_count for item in nodes),
            "compare": compare_context(versions),
        }
    )
    return context
