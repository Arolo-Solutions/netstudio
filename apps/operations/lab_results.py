"""What NetStudio does with the lab jobs the daemon reports, and with the end of lab operations.

Result handlers (formats in ``tests/contract/labs.json`` and its README section):

- ``lab.deploy``: node containers, volumes created on the host, pending port forwards
  marked deployed, the startup file of each node (``boot_files.record_deployed``).
- ``lab.inspect``: node runtime fields, then ``running`` or ``degraded`` from them.
- ``lab.stop_nodes``, ``lab.start_nodes`` (``nodes``), ``node.restart`` (``node``): node
  runtime fields. A node the daemon reports ``exited`` while its lab is pausing or paused is
  stored ``paused``. A ``node.restart`` that wrote a startup file records it.
- ``lab.destroy``: containers forgotten, leftovers logged, ``cleanup_pending`` cleared.

Not stored: the ``mgmt_ipv4`` of the nodes (NetStudio allocated it), the
``links`` of ``lab.inspect`` (endpoints only, from the topology). The state ``missing`` (no
container) is stored as unknown with no container id.

Operation end handlers: a lab operation that fails leaves its lab ``failed``; a stop
that succeeds leaves it ``stopped``, a pause ``paused``. The results of an operation cancelled
by a force stop are ignored.

Registered by ``OperationsConfig.ready()``.
"""

import logging
from typing import Any

from django.db.models import QuerySet
from django.utils import timezone

from apps.labs.models import Lab, Node, NodeVolume, PortForward
from apps.labs.services import forwards, readiness
from apps.labs.services.boot_files import record_deployed
from apps.labs.services.readiness import set_readiness
from apps.labs.signals import forwards_settled
from apps.operations.handlers import operation_handler, result_handler
from apps.operations.models import Job, Operation

logger = logging.getLogger(__name__)

#: Container states the daemon reports that ``Node.RuntimeState`` knows; others are unknown.
_KNOWN_STATES = frozenset(Node.RuntimeState.values)
#: State the daemon reports for a node of the topology without a container.
MISSING = "missing"
#: Operation kinds that leave the lab ``failed`` when they fail, from these states.
_FAILS_LAB = {
    Operation.Kind.LAB_START: (Lab.State.DEPLOYING,),
    Operation.Kind.LAB_STOP: (Lab.State.STOPPING,),
    Operation.Kind.LAB_PAUSE: (Lab.State.PAUSING,),
    Operation.Kind.LAB_RESUME: (Lab.State.RESUMING,),
    Operation.Kind.LAB_REDEPLOY: (Lab.State.STOPPING, Lab.State.DEPLOYING),
}


class BadResult(ValueError):
    """The result of a lab job does not match the contract; the job fails."""


# Reading results.


def _nodes(result: dict[str, Any], key: str = "nodes") -> list[dict[str, str]]:
    """Return the nodes of a result: ``name``, ``state``, ``container_id`` per node.

    ``key`` is ``nodes`` (a list) or ``node`` (one node, the result of ``node.restart``).
    """
    items = result.get(key)
    if items is None:
        return []
    if key == "node":
        items = [items]
    if not isinstance(items, list):
        raise BadResult(f"'{key}' must be a list.")
    nodes = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise BadResult(f"Each node of '{key}' needs a 'name'.")
        node = {"name": item["name"]}
        for key in ("state", "container_id", "mgmt_ipv4", "health"):
            value = item.get(key)
            if value is not None and not isinstance(value, str):
                raise BadResult(f"'{key}' of node {item['name']} must be a string.")
            if value is not None:
                node[key] = value
        nodes.append(node)
    return nodes


def _strings(result: dict[str, Any], key: str) -> list[str]:
    """Return ``result[key]`` as a list of strings (empty when missing)."""
    items = result.get(key) or []
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise BadResult(f"'{key}' must be a list of strings.")
    return items


#: Lab states in which a stopped container is a paused node, not a crashed one.
_PAUSE_STATES = frozenset({Lab.State.PAUSING, Lab.State.PAUSED})


def _runtime_state(value: str | None, lab: Lab) -> str:
    """Return the ``Node.RuntimeState`` of a Docker container state of a node of ``lab``.

    A pause stops the containers (``docker stop``): Docker then reports them
    ``exited``. While the lab is pausing or paused, that is the node ``paused``, so the
    map and the Nodes tab do not show a paused lab as crashed.
    """
    state = value if value in _KNOWN_STATES else Node.RuntimeState.UNKNOWN
    if state == Node.RuntimeState.EXITED and lab.state in _PAUSE_STATES:
        return Node.RuntimeState.PAUSED
    return state


# Applying results.


def _lab_of(job: Job) -> Lab | None:
    """Return the lab of a succeeded job of an operation still in progress, or None.

    A failed job changes nothing here (the operation handler deals with the lab), and the
    results of an operation cancelled by a force stop are ignored.
    """
    if job.status != Job.Status.SUCCEEDED:
        return None
    operation = job.operation
    if operation.status == Operation.Status.CANCELLED:
        operation.append_log([f"Result of {job.type} ignored: the operation was cancelled."])
        return None
    return operation.lab


def apply_nodes(lab: Lab, reported: list[dict[str, str]], *, missing_gone: bool) -> list[Node]:
    """Store the runtime fields of the reported nodes; return every node of the lab.

    With ``missing_gone`` (an inspect), a node the daemon did not report has no container.
    The Docker health of each node goes with its state: a node
    reported without ``health`` has no healthcheck (or an older daemon), one that does not run
    has no readiness at all. The SSH probe comes with the inventory only.
    """
    now = timezone.now()
    by_name = {item["name"]: item for item in reported}
    nodes = list(lab.nodes.order_by("name"))
    changed = []
    for node in nodes:
        item = by_name.get(node.name)
        if item is None:
            if not missing_gone:
                continue
            node.container_id = ""
            node.runtime_state = Node.RuntimeState.UNKNOWN
        else:
            node.runtime_state = _runtime_state(item.get("state"), lab)
            if item.get("state") == MISSING:
                node.container_id = ""
            elif "container_id" in item:
                node.container_id = item["container_id"][:64]
        # A node stopped from NetStudio stays marked while its container is exited; running
        # again (Start, Restart, a deploy, a start by hand) or gone clears it.
        if node.runtime_state == Node.RuntimeState.RUNNING or not node.container_id:
            node.user_stopped = False
        set_readiness(
            node,
            running=node.runtime_state == Node.RuntimeState.RUNNING,
            now=now,
            health=(item or {}).get("health", ""),
        )
        node.runtime_seen_at = node.updated_at = now
        changed.append(node)
    Node.objects.bulk_update(
        changed,
        [
            "container_id",
            "runtime_state",
            "user_stopped",
            "runtime_seen_at",
            "updated_at",
            *readiness.FIELDS,
        ],
    )
    unknown = sorted(set(by_name) - {node.name for node in nodes})
    if unknown:
        logger.warning("Lab %s: the daemon reported unknown nodes %s", lab.pk, unknown)
    return nodes


def _apply_volumes(job: Job, lab: Lab) -> None:
    """Record the volumes ``lab.deploy`` created.

    ``clear_pending`` volumes become ``active``; a volume created empty while it was expected
    on the host (created there before, not asked to be recreated) is logged as a warning.
    """
    items = job.result.get("volumes") or []
    if not isinstance(items, list):
        raise BadResult("'volumes' must be a list.")
    created = {
        item.get("docker_name")
        for item in items
        if isinstance(item, dict) and item.get("status") == "created"
    }
    recreate = {
        item.get("docker_name") for item in job.payload.get("volumes", []) if item.get("recreate")
    }
    names = {item.get("docker_name") for item in job.payload.get("volumes", [])}
    now = timezone.now()
    lines = []
    for volume in lab.volumes.filter(docker_name__in=names).select_related("node"):
        fields = []
        if volume.docker_name in created:
            if volume.created_on_host_at and volume.docker_name not in recreate:
                owner = volume.node.name if volume.node else "a removed node"
                lines.append(
                    f"Warning: volume {volume.name} of {owner} was expected on the host and"
                    " was created empty."
                )
            volume.created_on_host_at = now
            fields.append("created_on_host_at")
        if volume.status == NodeVolume.Status.CLEAR_PENDING and volume.docker_name in recreate:
            volume.status = NodeVolume.Status.ACTIVE
            volume.size_bytes = 0
            fields += ["status", "size_bytes"]
        if fields:
            volume.save(update_fields=[*fields, "updated_at"])
    job.operation.append_log(lines)


def _apply_forwards(job: Job, lab: Lab) -> None:
    """Apply the pending port forwards the deployment published.

    Only the rules of the YAML count (ids in the operation options, ``published_ids``): a
    published ``pending_add`` rule is ``deployed``, a ``pending_remove`` rule left out is
    deleted. A change made while the start ran waits for the next start: a rule removed then
    stays ``pending_remove`` (Docker publishes its port), a rule added stays ``pending_add``,
    and a ``deployed`` rule left out of the YAML (a removal discarded meanwhile) becomes
    ``pending_add``.
    """
    now = timezone.now()
    rules = lab.port_forwards.all()
    ids = job.operation.options.get(forwards.PUBLISHED_OPTION)
    if ids is None:
        published = rules.exclude(status=PortForward.Status.PENDING_REMOVE)
        ids = list(published.values_list("pk", flat=True))
    added = rules.filter(status=PortForward.Status.PENDING_ADD, pk__in=ids).update(
        status=PortForward.Status.DEPLOYED, deployed_at=now, updated_at=now
    )
    removed, _ = rules.filter(status=PortForward.Status.PENDING_REMOVE).exclude(pk__in=ids).delete()
    missed = (
        rules.filter(status=PortForward.Status.DEPLOYED)
        .exclude(pk__in=ids)
        .update(status=PortForward.Status.PENDING_ADD, updated_at=now)
    )
    lines = []
    if added or removed:
        lines.append(f"Port forwards applied: {added} added, {removed} removed.")
    if missed:
        lines.append(f"{missed} port forward(s) not in this deployment are pending again.")
    job.operation.append_log([*forwards_log(rules.filter(pk__in=ids)), *lines])
    if added or removed or missed:
        forwards_settled.send(sender=Lab, lab=lab)


#: Port forwards per ``forwards:`` line of the log.
FORWARDS_PER_LINE = 4


def forwards_log(published: QuerySet[PortForward]) -> list[str]:
    """Return the ``forwards:`` lines of a deployment: ``20022→spine1:22``, four per line.

    ``published`` are the port forward rules of the YAML; ``forwards: none`` when there is
    none.
    """
    rules = published.select_related("node").order_by("host_port")
    items = [
        f"{rule.host_port}→{rule.node.name}:{rule.node_port}"
        + ("" if rule.protocol == PortForward.Protocol.TCP else f"/{rule.protocol}")
        for rule in rules
    ]
    if not items:
        return ["forwards: none"]
    return [
        "forwards: " + " ".join(items[start : start + FORWARDS_PER_LINE])
        for start in range(0, len(items), FORWARDS_PER_LINE)
    ]


@result_handler(Job.Type.LAB_DEPLOY)
def apply_lab_deploy(job: Job) -> None:
    """Store what the deployment created: containers, volumes, port forwards."""
    lab = _lab_of(job)
    if lab is None:
        return
    apply_nodes(lab, _nodes(job.result), missing_gone=False)
    _apply_volumes(job, lab)
    _apply_forwards(job, lab)
    for node in lab.nodes.select_related("template"):
        record_deployed(node, job.payload)


@result_handler(Job.Type.LAB_INSPECT)
def apply_lab_inspect(job: Job) -> None:
    """Store the node states and derive ``running`` or ``degraded``.

    The lab moves only from a state the inspect can end (deploying, resuming, running,
    degraded) and only when the derived state differs.
    """
    lab = _lab_of(job)
    if lab is None:
        return
    nodes = apply_nodes(lab, _nodes(job.result), missing_gone=True)
    down = [node.name for node in nodes if node.is_down]
    held = [node.name for node in nodes if node.is_held_stopped]
    derived = Lab.State.DEGRADED if down else Lab.State.RUNNING
    lab.refresh_from_db(fields=["state"])
    if down:
        job.operation.append_log([f"Nodes not running: {', '.join(down)}."])
    if held:
        job.operation.append_log([f"Stopped from NetStudio: {', '.join(held)}."])
    if lab.state != derived and Lab.can_transition(lab.state, derived):
        lab.transition_to(derived, reason=f"inspect, job {job.pk}")
        job.operation.append_log([f"Lab {lab.name} is {derived}."])


@result_handler(Job.Type.LAB_STOP_NODES)
@result_handler(Job.Type.LAB_START_NODES)
@result_handler(Job.Type.NODE_RESTART)
def apply_node_states(job: Job) -> None:
    """Store the node states reported by a pause, a resume or a node restart.

    The ``lab.stop_nodes`` of a Stop node marks the nodes it stopped (``user_stopped``), so
    that the inspect after it and the inventory keep the lab ``running``.
    """
    lab = _lab_of(job)
    if lab is None:
        return
    key = "node" if job.type == Job.Type.NODE_RESTART else "nodes"
    apply_nodes(lab, _nodes(job.result, key), missing_gone=False)
    if job.type == Job.Type.LAB_STOP_NODES and job.operation.kind == Operation.Kind.NODE_STOP:
        lab.nodes.filter(
            name__in=job.payload.get("nodes") or [], runtime_state=Node.RuntimeState.EXITED
        ).update(user_stopped=True)
    if job.type == Job.Type.NODE_RESTART and job.payload.get("files"):
        node = lab.nodes.select_related("template").filter(name=job.payload.get("node")).first()
        if node is not None:
            record_deployed(node, job.payload)


@result_handler(Job.Type.LAB_DESTROY)
def apply_lab_destroy(job: Job) -> None:
    """Forget the containers, log the leftovers and clear ``cleanup_pending``.

    The destroy of a stop or a force stop settles the pending port forwards
    (``forwards.settle_stopped``: a change is pending only on a deployed lab).

    The destroy of an Apply now moves the lab on to its start (``redeploy.destroyed``).
    """
    lab = _lab_of(job)
    if lab is None:
        return
    leftovers = _strings(job.result, "leftovers")
    if leftovers:
        job.operation.append_log([f"Warning: left on the host: {', '.join(leftovers)}."])
    elif job.result.get("ok") is False:
        job.operation.append_log(["Warning: the daemon reports something left on the host."])
    lab.nodes.update(
        container_id="",
        runtime_state=Node.RuntimeState.UNKNOWN,
        runtime_seen_at=timezone.now(),
        **readiness.CLEARED,
    )
    if Lab.objects.filter(pk=lab.pk, cleanup_pending=True).exists():
        lab.cleanup_pending = False
        lab.save(update_fields=["cleanup_pending", "updated_at"])
        job.operation.append_log([f"Host cleaned up after the force stop of {lab.name}."])
    if job.operation.kind in (Operation.Kind.LAB_STOP, Operation.Kind.LAB_FORCE_STOP):
        added, removed = forwards.settle_stopped(lab)
        if added or removed:
            job.operation.append_log(
                [
                    f"Pending port forwards settled: {added} kept, {removed} removed;"
                    " the next start deploys them."
                ]
            )
    if job.operation.kind == Operation.Kind.LAB_REDEPLOY:
        from apps.operations.services.redeploy import destroyed  # it imports this module

        destroyed(job.operation, lab)


# End of the operations.


@operation_handler(
    Operation.Kind.LAB_START,
    Operation.Kind.LAB_STOP,
    Operation.Kind.LAB_PAUSE,
    Operation.Kind.LAB_RESUME,
    Operation.Kind.NODE_RESTART,
    Operation.Kind.NODE_STOP,
    Operation.Kind.NODE_START,
    Operation.Kind.LAB_FORCE_STOP,
    Operation.Kind.LAB_REDEPLOY,
)
def end_lab_operation(operation: Operation) -> None:
    """Move the lab at the end of its operation.

    Failed: a start, stop, pause or resume leaves the lab ``failed`` (the log tells why),
    and so does an Apply now once its destroy is queued (no rollback: a failed
    extraction leaves the lab as it is); a node restart leaves it as it is; a failed cleanup
    keeps ``cleanup_pending``.
    Succeeded: a stop leaves the lab ``stopped``, a pause ``paused``; a start, a resume and a
    restart already got their state from ``lab.inspect``.
    """
    lab = operation.lab
    if lab is None:
        return
    lab.refresh_from_db(fields=["state"])
    reason = f"{operation.kind}, operation {operation.pk} {operation.status}"
    if operation.status == Operation.Status.FAILED:
        if lab.state in _FAILS_LAB.get(operation.kind, ()):
            lab.transition_to(Lab.State.FAILED, reason=reason)
            operation.append_log([f"Lab {lab.name} is failed."])
        elif operation.kind == Operation.Kind.LAB_FORCE_STOP:
            operation.append_log(["The cleanup failed: something may be left on the host."])
        return
    target = {
        Operation.Kind.LAB_STOP: (Lab.State.STOPPING, Lab.State.STOPPED),
        Operation.Kind.LAB_PAUSE: (Lab.State.PAUSING, Lab.State.PAUSED),
    }.get(operation.kind)
    if target is not None and lab.state == target[0]:
        lab.transition_to(target[1], reason=reason)
        operation.append_log([f"Lab {lab.name} is {target[1]}."])
    if (
        operation.kind == Operation.Kind.LAB_START
        and operation.status == Operation.Status.SUCCEEDED
    ):
        # The management services of the nodes first, then the first start of a tool:
        # provision it (an instance already provisioned is left alone). The provisioning
        # follows the end of the services run (service_results).
        from apps.operations.services.mgmt_services import enable_services
        from apps.operations.services.provision import auto_provision

        if enable_services(lab) is None:
            auto_provision(lab)
