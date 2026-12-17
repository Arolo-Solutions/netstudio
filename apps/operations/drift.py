"""Labs and containers of the daemon inventory: drift of the NetStudio labs and unmanaged labs.

The daemon lists the containerlab labs of its host with their containers every 5 min and after
the jobs that change them. For each NetStudio lab of the host:

- ``running`` / ``degraded``: node runtime fields from the containers, then ``running`` when
  every node runs, else ``degraded`` (the derivation of ``lab.inspect``);
- ``paused``: a node without a container makes the lab ``degraded``;
- ``stopped``: containers of the lab on the host make it ``degraded`` (a stop cleans them up);
- other states are left to the operation in progress, or to the user (``failed``).

A lab with an operation in progress, one that ended less than ``GRACE`` ago (the inventory
may have been read before its last job), or a cleanup pending after a force stop is skipped.
Each change of state is recorded as a ``state_refresh`` operation, the "Drift" row of the
Activity tab. The Docker health and SSH probe of each node are stored for
every deployed lab, skipped or not: they never move the lab.

Labs NetStudio did not deploy are stored as ``UnmanagedLab`` rows of the host (rebuilt on each
inventory, then grouped: ``apps.hosts.services.unmanaged``). Registered by
``OperationsConfig.ready()``.
"""

import logging
from datetime import timedelta
from typing import Any

from django.utils import timezone

from apps.daemonapi.payloads import InventoryLab, read_inventory_labs
from apps.daemonapi.services.inventory import inventory_consumer
from apps.hosts.models import Host, UnmanagedLab
from apps.hosts.services.unmanaged import group_unmanaged
from apps.labs.models import Lab, Node
from apps.labs.services.readiness import Reported, apply_readiness
from apps.operations.lab_results import apply_nodes
from apps.operations.models import HOLDS_LAB, Operation

logger = logging.getLogger(__name__)

#: How long after the end of a lab operation the inventory leaves the lab alone.
GRACE = timedelta(seconds=30)
#: States the inventory can move a lab from (drift).
CHECKED_STATES = (Lab.State.RUNNING, Lab.State.DEGRADED, Lab.State.PAUSED, Lab.State.STOPPED)


@inventory_consumer
def apply_inventory_labs(host: Host, inventory: dict[str, list[Any]]) -> None:
    """Check the NetStudio labs of ``host`` against the inventory; store the unmanaged labs."""
    reported = read_inventory_labs(inventory)
    labs = {lab.pk: lab for lab in Lab.objects.filter(host=host).exclude(state=Lab.State.DRAFT)}
    by_name = {lab.name: lab for lab in labs.values()}
    found: dict[int, InventoryLab] = {}
    unmanaged = []
    for item in reported:
        lab = labs.get(item.lab_id) if item.lab_id is not None else by_name.get(item.name)
        if lab is None:
            unmanaged.append(item)
        else:
            found[lab.pk] = item
    for lab in labs.values():
        if lab.state in CHECKED_STATES:
            check_lab(lab, found.get(lab.pk))
        # Readiness does not move the lab: stored even while an operation holds it (a start
        # shows its nodes booting).
        apply_readiness(lab, _readiness(found.get(lab.pk)), missing_cleared=True)
    store_unmanaged(host, unmanaged)


def _readiness(item: InventoryLab | None) -> list[Reported]:
    """Return the readiness the inventory reports for the containers of ``item``."""
    if item is None:
        return []
    return [
        Reported(c.node, c.state, c.health, c.ssh_ready, c.service_ports) for c in item.containers
    ]


def _skipped(lab: Lab) -> bool:
    """Lock ``lab`` and return True when the inventory must leave it alone (see module)."""
    locked = Lab.objects.select_for_update().get(pk=lab.pk)
    lab.state, lab.cleanup_pending = locked.state, locked.cleanup_pending
    if lab.state not in CHECKED_STATES or lab.cleanup_pending:
        return True
    # A "Refresh state" waits for this very inventory: it does not hold the lab.
    operations = Operation.objects.filter(HOLDS_LAB, lab=lab)
    return (
        operations.filter(status__in=Operation.ACTIVE_STATUSES).exists()
        or operations.filter(finished_at__gt=timezone.now() - GRACE).exists()
    )


def _reported_nodes(item: InventoryLab | None) -> list[dict[str, str]]:
    """Return the containers of ``item`` as the node results of a lab job."""
    if item is None:
        return []
    return [
        {"name": c.node, "state": c.state, "container_id": c.id, "health": c.health}
        for c in item.containers
    ]


def check_lab(lab: Lab, item: InventoryLab | None) -> None:
    """Compare ``lab`` with its containers on the host (``item``, None when none is listed)."""
    if _skipped(lab):
        return
    reported = _reported_nodes(item)
    if lab.state == Lab.State.STOPPED:
        if not reported:
            return
        apply_nodes(lab, reported, missing_gone=True)
        names = ", ".join(sorted(node["name"] for node in reported))
        _record(lab, Lab.State.DEGRADED, f"containers found while the lab is stopped: {names}")
        return
    nodes = apply_nodes(lab, reported, missing_gone=True)
    present = {node["name"] for node in reported}
    if lab.state == Lab.State.PAUSED:
        missing = [node.name for node in nodes if node.name not in present]
        if missing:
            names = ", ".join(missing)
            _record(lab, Lab.State.DEGRADED, f"containers missing while the lab is paused: {names}")
        return
    down = [node for node in nodes if node.is_down]
    derived = Lab.State.DEGRADED if down else Lab.State.RUNNING
    if derived == lab.state:
        return
    if down:
        what = ", ".join(f"{node.name} {_state_text(node, present)}" for node in down)
    else:
        what = "every node running"
    _record(lab, derived, what)


def _state_text(node: Node, present: set[str]) -> str:
    """Return how a node that is not running reads in the activity."""
    if node.name not in present:
        return "has no container"
    if node.runtime_state == Node.RuntimeState.UNKNOWN:
        return "in an unknown state"
    return node.runtime_state


def _record(lab: Lab, state: str, what: str) -> None:
    """Move ``lab`` to ``state`` and record it as a ``state_refresh`` operation."""
    previous = lab.state
    lab.transition_to(state, reason=f"inventory: {what}")
    now = timezone.now()
    summary = f"{what}, lab {state}"
    Operation.objects.create(
        kind=Operation.Kind.STATE_REFRESH,
        host=lab.host,
        lab=lab,
        status=Operation.Status.SUCCEEDED,
        started_at=now,
        finished_at=now,
        summary=summary[:500],
        log=f"Inventory of host {lab.host.name}: {what}.\nLab {lab.name}: {previous} -> {state}.\n",
    )
    logger.info("Lab %s: drift, %s", lab.pk, summary)


def store_unmanaged(host: Host, items: list[InventoryLab]) -> None:
    """Rebuild the unmanaged labs of ``host``: keep the ones still listed, drop the others."""
    now = timezone.now()
    current = {lab.name: lab for lab in host.unmanaged_labs.all()}
    for item in items:
        nodes = [_unmanaged_node(c) for c in sorted(item.containers, key=lambda c: c.node)]
        fields = {
            "nodes": nodes,
            "network": item.network,
            "subnet": item.subnet,
            "topology_file": item.topology_file,
            "topology_nodes": list(item.topology_nodes),
        }
        lab = current.pop(item.name, None)
        if lab is None:
            UnmanagedLab.objects.create(host=host, name=item.name[:128], seen_at=now, **fields)
            logger.info("Host %s: unmanaged lab %s found", host.pk, item.name)
        elif any(getattr(lab, key) != value for key, value in fields.items()):
            for key, value in fields.items():
                setattr(lab, key, value)
            lab.save(update_fields=[*fields, "updated_at"])
    if current:
        UnmanagedLab.objects.filter(pk__in=[lab.pk for lab in current.values()]).delete()
    group_unmanaged(host)


def _unmanaged_node(container) -> dict[str, str]:
    """Return the ``UnmanagedLab.nodes`` item of an inventory container.

    ``kind`` and ``image_id`` only when the daemon sent them (Manage).
    """
    node = {"name": container.node, "container": container.name, "state": container.state}
    if container.kind:
        node["kind"] = container.kind
    if container.image_id:
        node["image_id"] = container.image_id
    return node
