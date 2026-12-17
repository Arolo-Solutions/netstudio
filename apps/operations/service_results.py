"""What NetStudio does when the run that enables the management services ends.

The lines that still failed are named in the operation log; the start stays successful. Then the
provisioning of the tools never provisioned follows, as after a start without services.
"""

from apps.operations.handlers import operation_handler
from apps.operations.models import Operation
from apps.operations.services import provision
from apps.operations.services.mgmt_services import enabled_nodes, failed_lines


@operation_handler(Operation.Kind.SERVICES_ENABLE)
def end_services(operation: Operation) -> None:
    """Log the services not enabled, sum the run up, then provision the tools of the lab."""
    failed = list(dict.fromkeys(failed_lines(operation)))
    if failed:
        operation.append_log(
            [
                "Not enabled after 10 minutes (the command still fails): "
                + ", ".join(failed)
                + ". Check the enable commands of the template."
            ]
        )
    if not operation.summary:
        nodes = enabled_nodes(operation)
        if operation.status == Operation.Status.SUCCEEDED and not failed:
            summary = f"Management services enabled on {', '.join(nodes)}."
        elif operation.status == Operation.Status.SUCCEEDED:
            summary = f"Not enabled: {', '.join(failed)}."
        else:
            summary = "The management services could not be enabled: see the log."
        operation.summary = summary[:500]
        operation.save(update_fields=["summary", "updated_at"])
    if (
        operation.status in (Operation.Status.SUCCEEDED, Operation.Status.FAILED)
        and operation.lab is not None
    ):
        provision.auto_provision(operation.lab)
