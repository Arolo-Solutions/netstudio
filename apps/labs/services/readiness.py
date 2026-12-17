"""Node readiness: Docker health and SSH probe.

The daemon reports, per lab container, its Docker healthcheck status (``health``) with the
inventory and the lab job results, and the SSH probe of its management address
(``ssh_ready``) with the inventory and the readiness report sent every 30 s while a node is not
ready. This module stores them on the nodes and says what the pages show:

- **Booting**: a running node whose health is ``starting`` or ``unhealthy`` (``Node.is_booting``),
  "since" the first report that saw that health (``health_since``);
- **SSH ready**: port 22 of its management address answered with an SSH banner;
- **Ready**: running, not booting, and answering SSH when it is a router or a firewall that
  was probed (``Node.is_ready``). An app, or a node the daemon did not probe (management off,
  older daemon), is ready on its health alone.

A node that does not run has none of these: its readiness fields are cleared.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from django.db.models import Q
from django.utils import timezone

from apps.labs.models import Lab, Node

#: Readiness fields of a node, as ``QuerySet.update`` takes them to clear them.
CLEARED = {
    "health": Node.Health.NONE,
    "health_since": None,
    "ssh_ready": None,
    "ssh_checked_at": None,
    "service_ports": {},
}
#: Field names, for ``bulk_update``.
FIELDS = tuple(CLEARED)
#: Lab states whose nodes are counted on the lab page ("3 / 5 nodes ready").
COUNTED_STATES = frozenset({Lab.State.RUNNING, Lab.State.DEGRADED})


class _Keep:
    """Marker: leave this readiness field as it is."""


KEEP = _Keep()


@dataclass(frozen=True)
class Reported:
    """What the daemon reported of one container of a lab: node name, state, readiness."""

    node: str
    state: str
    health: str = ""
    #: None when the daemon did not probe it.
    ssh_ready: bool | None = None
    #: The TCP check of each published node port (``"57400/tcp": True``); None when not sent.
    service_ports: dict[str, bool] | None = None


def set_readiness(
    node: Node,
    *,
    running: bool,
    now: datetime,
    health: str | _Keep = KEEP,
    ssh_ready: bool | None | _Keep = KEEP,
    service_ports: dict[str, bool] | None | _Keep = KEEP,
) -> list[str]:
    """Set the readiness fields of ``node``; return the names of the fields that changed.

    ``health`` and ``ssh_ready`` are left alone when ``KEEP`` (a job result carries no SSH
    probe). A node that does not run is cleared. ``health_since`` moves only when the health
    changes; ``ssh_checked_at`` is the time of each probe.
    """
    if not running:
        values: dict = dict(CLEARED)
    else:
        values = {}
        if not isinstance(health, _Keep):
            value = health if health in Node.Health.values else Node.Health.NONE
            if value != node.health:
                values["health"] = value
                values["health_since"] = now if value else None
        if not isinstance(ssh_ready, _Keep):
            values["ssh_ready"] = ssh_ready
            values["ssh_checked_at"] = now if ssh_ready is not None else None
        if not isinstance(service_ports, _Keep):
            values["service_ports"] = dict(service_ports or {})
    changed = []
    for key, value in values.items():
        if getattr(node, key) != value:
            setattr(node, key, value)
            changed.append(key)
    return changed


def apply_readiness(lab: Lab, reported: Iterable[Reported], *, missing_cleared: bool) -> None:
    """Store the readiness the daemon reported for the containers of ``lab``.

    With ``missing_cleared`` (an inventory, which lists every container), a node without a
    reported container is cleared; a readiness report leaves the nodes it does not list alone.
    """
    now = timezone.now()
    by_name = {item.node: item for item in reported}
    changed = []
    for node in lab.nodes.all():
        item = by_name.get(node.name)
        if item is None:
            if not missing_cleared:
                continue
            fields = set_readiness(node, running=False, now=now)
        else:
            fields = set_readiness(
                node,
                running=item.state == Node.RuntimeState.RUNNING,
                now=now,
                health=item.health,
                ssh_ready=item.ssh_ready,
                service_ports=item.service_ports,
            )
        if fields:
            changed.append(node)
    if changed:
        Node.objects.bulk_update(changed, FIELDS)


def apply_host_readiness(host, items: Iterable[tuple[str, int | None, Reported]]) -> int:
    """Store a readiness report of ``host``: ``(lab name, lab id, container)`` items.

    The lab is the NetStudio lab of that id on the host, else the deployed lab of that name
    (as the inventory matches it); containers of other labs are ignored. Returns the
    number of labs updated.
    """
    grouped: dict[tuple[str, int | None], list[Reported]] = {}
    for name, lab_id, item in items:
        grouped.setdefault((name, lab_id), []).append(item)
    if not grouped:
        return 0
    labs = Lab.objects.filter(host=host).exclude(state=Lab.State.DRAFT)
    by_id = {lab.pk: lab for lab in labs}
    by_name = {lab.name: lab for lab in by_id.values()}
    updated = 0
    for (name, lab_id), reported in grouped.items():
        lab = by_id.get(lab_id) if lab_id is not None else by_name.get(name)
        if lab is None:
            continue
        apply_readiness(lab, reported, missing_cleared=False)
        updated += 1
    return updated


def clear_readiness(nodes) -> None:
    """Clear the readiness fields of the ``nodes`` queryset (their containers are gone)."""
    nodes.filter(
        ~Q(health=Node.Health.NONE)
        | Q(health_since__isnull=False)
        | Q(ssh_ready__isnull=False)
        | Q(ssh_checked_at__isnull=False)
        | ~Q(service_ports={})
    ).update(**CLEARED)


def ready_summary(lab: Lab, nodes: list[Node] | None = None) -> dict | None:
    """Return the "3 / 5 nodes ready" of the lab page head, or None when it says nothing.

    Only for a running or degraded lab on a host that is not offline, and only while a
    running node is booting or does not answer SSH yet, or a node was stopped from NetStudio
    (a node that does not run on its own is the degraded callout's business): ``ready`` and
    ``total`` counts (the stopped nodes left out), ``waiting`` the names of the running nodes
    not ready, ``stopped`` (only when there are some) the names of the nodes stopped from
    NetStudio.
    """
    if lab.state not in COUNTED_STATES or lab.host_unreachable:
        return None
    if nodes is None:
        nodes = list(lab.nodes.select_related("template").order_by("name"))
    waiting = [node.name for node in nodes if node.is_booting or node.ssh_waiting]
    stopped = [node.name for node in nodes if node.is_held_stopped]
    if not waiting and not stopped:
        return None
    ready = sum(1 for node in nodes if node.is_ready)
    summary = {"ready": ready, "total": len(nodes) - len(stopped), "waiting": waiting}
    if stopped:
        summary["stopped"] = stopped
    return summary
