"""What NetStudio keeps of a Run command (``node.exec``).

The outputs stay in the result of the job, for the dialog that ran the command. The operation
log gets one line per node (done or failed, and how long it took), the activity the nodes that
failed; the outputs themselves may be long and are not repeated there.

The status tells the truth, as for an extraction: the command failed on every node, the
operation fails; on some of them, it succeeds with the failed nodes in ``FAILED_OPTION`` (the
activity shows it "Partly failed", the end notice is a warning).
"""

from apps.operations.config_results import FAILED_OPTION
from apps.operations.handlers import result_handler
from apps.operations.models import Job, Operation
from apps.operations.services.node_exec import outputs


@result_handler(Job.Type.NODE_EXEC)
def log_node_exec(job: Job) -> None:
    """Log how each node answered and sum the run up on the operation."""
    answers = outputs(job)
    operation = job.operation
    if not answers:
        return
    lines = []
    for answer in answers:
        if answer.ok:
            lines.append(f"{answer.node}: done in {answer.seconds} s.")
        else:
            lines.append(
                f"{answer.node}: failed after {answer.seconds} s: {answer.error or 'no answer'}."
            )
    operation.append_log(lines)
    failed = {
        answer.node: (answer.error or "no answer")[:300] for answer in answers if not answer.ok
    }
    if not failed:
        return  # the title says it all: "Run command on leaf1, spine1"
    summary = f"{len(failed)} of {len(answers)} failed: {', '.join(failed)}"
    operation.summary = summary[:500]
    operation.options = {**(operation.options or {}), FAILED_OPTION: failed}
    operation.save(update_fields=["summary", "options", "updated_at"])
    if len(failed) == len(answers) and operation.is_active:
        operation.finish(Operation.Status.FAILED, summary)
