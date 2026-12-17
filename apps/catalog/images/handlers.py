"""What NetStudio does when the job or the operation of an image build ends."""

from apps.catalog.images.services import build
from apps.operations.handlers import operation_handler, result_handler
from apps.operations.models import Job, Operation


@result_handler(Job.Type.IMAGE_BUILD)
def apply_image_build(job: Job) -> None:
    """Log the result of ``image.build``; the build ends once its archive is verified too."""
    build.job_ended(job)


@operation_handler(Operation.Kind.IMAGE_BUILD)
def end_image_build(operation: Operation) -> None:
    """A build operation that failed (a job failed or expired) fails its build."""
    build.operation_ended(operation)
