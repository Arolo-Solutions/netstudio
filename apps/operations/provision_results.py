"""What NetStudio does with the result of a ``tool.provision`` job.

The daemon returns the steps with their status and the values it kept (``captured``: the token
of the ``netstudio`` account, ids). The kept values are stored encrypted on the instance
(``LabStack.provision_state``) and never in the stored job result: the scrubber keeps the
steps and the names of the kept values only.
"""

import logging

from apps.labs.models import LabStack
from apps.operations.handlers import operation_handler, result_handler, result_scrubber
from apps.operations.models import Job, Operation
from apps.operations.services import provision

logger = logging.getLogger(__name__)


@result_scrubber(Job.Type.TOOL_PROVISION)
def scrub_result(result: dict) -> dict:
    """Keep the steps and the names of the kept values, never the values."""
    steps = result.get("steps") if isinstance(result, dict) else None
    captured = result.get("captured") if isinstance(result, dict) else None
    scrubbed = {
        "steps": steps if isinstance(steps, list) else [],
        "kept": sorted(captured) if isinstance(captured, dict) else [],
    }
    phases = result.get("nodes") if isinstance(result, dict) else None
    if isinstance(phases, list):
        scrubbed["nodes"] = [
            {
                "name": str(phase.get("name", "")),
                "status": str(phase.get("status", "")),
                "kept": sorted(phase["captured"])
                if isinstance(phase.get("captured"), dict)
                else [],
            }
            for phase in phases
            if isinstance(phase, dict)
        ]
    return scrubbed


@result_handler(Job.Type.TOOL_PROVISION)
def apply_result(job: Job) -> None:
    """Store the kept values; a complete run also marks the instance provisioned."""
    raw = getattr(job, "private_result", None) or {}
    captured = raw.get("captured") if isinstance(raw, dict) else None
    captured = {str(k): str(v) for k, v in (captured or {}).items()}
    instance = LabStack.objects.filter(pk=job.operation.options.get("instance_id")).first()
    if instance is None:
        return
    # The node phases (template sections of the packs): their kept values go on the nodes.
    provision.keep_node_values(instance.lab, raw.get("nodes") if isinstance(raw, dict) else None)
    if job.status == Job.Status.SUCCEEDED:
        provision.mark_done(instance, captured)
    else:
        provision.keep_partial(instance, captured)


@operation_handler(Operation.Kind.TOOL_PROVISION)
def end_provision(operation: Operation) -> None:
    """After an automatic run, provision the next instance never provisioned: whether the run
    succeeded or failed (one failing tool must not keep the others from being provisioned; the
    one that failed is not tried again by the chain). A cancelled run ends the chain."""
    if (
        operation.status in (Operation.Status.SUCCEEDED, Operation.Status.FAILED)
        and operation.options.get("auto")
        and operation.lab is not None
    ):
        provision.auto_provision(operation.lab)
    if (
        operation.status in (Operation.Status.SUCCEEDED, Operation.Status.FAILED)
        and operation.options.get("apply")
        and operation.lab is not None
    ):
        # Apply the packs: the next instance the packs reach, whatever this outcome.
        provision.apply_next(operation)


@operation_handler(Operation.Kind.STACK_RESET)
def end_reset(operation: Operation) -> None:
    """After the members were recreated, provision the instance again from nothing.

    A failed reset provisions nothing: the kept values are already forgotten, the user presses
    Provision once the members are back (the operation log says where it stopped).
    """
    if operation.status == Operation.Status.SUCCEEDED and operation.lab is not None:
        provision.auto_provision(operation.lab)
