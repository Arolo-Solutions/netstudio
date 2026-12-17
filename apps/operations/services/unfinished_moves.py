"""A lab move still running when this server loses the add-on package that runs moves.

The daemons go on with the jobs they hold. Without these handlers the import of a volume would
count as a success with no switch of the lab, and the next jobs would remove the volumes of the
source host: the result of a volume job fails the move here, and the lab stays where it is.
The package registers its own handlers after these ones, in place of them.
"""

from apps.labs.services import volume_archives as archives
from apps.operations.handlers import operation_handler, result_handler
from apps.operations.models import Job, Operation


class MoveUnavailable(Exception):
    """This edition of NetStudio does not move labs."""


@result_handler(Job.Type.VOLUME_EXPORT)
@result_handler(Job.Type.VOLUME_IMPORT)
def refuse_volume_job(job: Job) -> None:
    """Fail the job, so that the move stops before the switch and the cleanup of the source."""
    raise MoveUnavailable(f"No lab move in this edition: {job.type} refused.")


@operation_handler(Operation.Kind.LAB_MOVE)
def end_unfinished_move(operation: Operation) -> None:
    """Delete the archives left in NetStudio and say what the move leaves behind."""
    for archive in operation.volume_archives.all():
        archives.delete_archive(archive)
    if operation.status == Operation.Status.SUCCEEDED:
        return
    operation.append_log(
        [
            "This edition of NetStudio does not move labs: the move was stopped."
            " Copies of volumes may be left on the target host."
        ]
    )
