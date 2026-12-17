"""Enable the management services of the nodes after a start.

A node uses a management service of its template when it forwards the port of the service
(step 3). When the service has ``enable`` commands, they run in the node container once the
container is running (and healthy when it has a health check): each line is a shell command
(``sh -c``), the CLI included (``sr_cli -ec "..."``, ``Cli -p 15 -c "..."``), tried again every
10 s for up to 10 minutes while the NOS is still booting. A line that still fails is reported in
the operation; the start stays successful.

The run is a ``tool.provision`` job (its ``wait`` and ``exec`` steps): the daemon needs nothing
new. It is queued as the operation ``services_enable`` when a start succeeds, before the
provisioning of the tools, which follows it (``service_results``).
"""

import logging
from typing import Any

from django.db import transaction

from apps.labs.models import Lab, PortForward
from apps.labs.services.stack_render import container_name
from apps.operations.models import Job, Operation
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)

#: Name of the run in the daemon log (``provisioning <instance> in lab <lab>``).
RUN_NAME = "management services"
#: Seconds the run waits for a container to be running (and healthy): XRd and NX-OS boot slowly.
WAIT_SECONDS = 900
#: Each line is tried until it succeeds: every 10 s, 60 times (the CLI answers late).
RETRY = 'n=0; until sh -c "$1"; do n=$((n+1)); [ "$n" -ge 60 ] && exit 1; sleep 10; done'


def enable_steps(lab: Lab, name: str) -> list[dict[str, Any]]:
    """Return the ``wait`` and ``exec`` steps that enable the services of ``lab``.

    ``name``: the containerlab name of the lab (containers ``clab-<name>-<node>``). Only the
    nodes on the management network, the services they forward (a rule not pending removal)
    and that have ``enable`` commands; nodes in name order, services in port order.
    """
    steps: list[dict[str, Any]] = []
    nodes = (
        lab.nodes.filter(mgmt_on=True)
        .select_related("template")
        .prefetch_related("template__services", "port_forwards")
        .order_by("name")
    )
    for node in nodes:
        forwarded = {
            (rule.node_port, rule.protocol)
            for rule in node.port_forwards.all()
            if rule.status != PortForward.Status.PENDING_REMOVE
        }
        services = [
            item
            for item in node.template.services.all()
            if item.enable.strip() and (item.port, item.protocol) in forwarded
        ]
        if not services:
            continue
        container = container_name(name, node.name)
        steps.append(
            {
                "type": "wait",
                "name": f"{node.name}: ready",
                "container": container,
                "timeout": WAIT_SECONDS,
            }
        )
        for item in services:
            for line in (text.strip() for text in item.enable.splitlines()):
                if not line:
                    continue
                steps.append(
                    {
                        "type": "exec",
                        "name": f"{node.name}: {item.get_service_display()}",
                        "container": container,
                        "cmd": ["sh", "-c", RETRY, "netstudio", line],
                        "allow_failure": True,
                    }
                )
    return steps


def enable_services(lab: Lab) -> Operation | None:
    """Queue the operation ``services_enable`` of ``lab``, or return None when no node has a
    service to enable. Called when a start succeeds; the provisioning of the tools follows it.
    """
    from apps.operations.services.labs import deployed_name
    from apps.operations.services.provision import seal_payload

    steps = enable_steps(lab, deployed_name(lab))
    if not steps:
        return None
    payload = {
        "lab": lab.name,
        "instance": RUN_NAME,
        "base_url": "",
        "auth": "none",
        "steps": steps,
    }
    with transaction.atomic():
        operation = create_operation(
            Operation.Kind.SERVICES_ENABLE,
            host=lab.host,
            lab=lab,
            jobs=[(Job.Type.TOOL_PROVISION, seal_payload(payload))],
            options={},
        )
    nodes = sorted({step["name"].split(":")[0] for step in steps if step["type"] == "wait"})
    operation.append_log([f"Enabling the management services of {', '.join(nodes)}."])
    logger.info("Lab %s: management services queued (operation %s)", lab.pk, operation.pk)
    return operation


def failed_lines(operation: Operation) -> list[str]:
    """Return ``<node>: <service>`` of each line that still failed (``exit N, allowed``)."""
    job = operation.jobs.first()
    steps = (job.result or {}).get("steps", []) if job is not None else []
    return [
        str(step.get("name", ""))
        for step in steps
        if isinstance(step, dict) and str(step.get("detail", "")).startswith("exit ")
    ]


def enabled_nodes(operation: Operation) -> list[str]:
    """Return the nodes of the run, in order (the names of its ``wait`` steps)."""
    job = operation.jobs.first()
    steps = (job.result or {}).get("steps", []) if job is not None else []
    names = [
        str(step.get("name", "")).removesuffix(": ready")
        for step in steps
        if isinstance(step, dict) and str(step.get("name", "")).endswith(": ready")
    ]
    return list(dict.fromkeys(names))
