"""Result handlers: what NetStudio does with the result of a job, one handler per job type.

The app that owns the data registers the handler of a job type (``apps.daemonapi`` for
``host.facts``, the labs app for ``lab.inspect``...), so that ``apps.operations`` does not
depend on every app. A handler is called once, when the job ends (succeeded or failed), inside
the transaction that records the result; it reads ``job.status``, ``job.result`` and
``job.error``.

Operation handlers are called once when an operation ends (succeeded or failed through its
jobs), inside the transaction that ends it, so that the owner of the data can react to
the operation as a whole: a lab whose start failed goes to ``failed``, whichever job
failed. They read ``operation.status`` and ``operation.summary``.
"""

from collections.abc import Callable

from apps.operations.models import Job, Operation

ResultHandler = Callable[[Job], None]
OperationHandler = Callable[[Operation], None]

ResultScrubber = Callable[[dict], dict]

_handlers: dict[str, ResultHandler] = {}
_scrubbers: dict[str, ResultScrubber] = {}
_operation_handlers: dict[str, OperationHandler] = {}


def result_handler(job_type: str) -> Callable[[ResultHandler], ResultHandler]:
    """Register the decorated function as the result handler of ``job_type``."""
    if job_type not in Job.Type.values:
        raise ValueError(f"Unknown job type {job_type}")

    def register(handler: ResultHandler) -> ResultHandler:
        _handlers[job_type] = handler
        return handler

    return register


def result_scrubber(job_type: str) -> Callable[[ResultScrubber], ResultScrubber]:
    """Register the decorated function as the scrubber of the results of ``job_type``.

    A result that carries secrets (the token a provisioning made) is never stored as the daemon
    sent it: ``finish_job`` stores the scrubbed result, and hands the raw one to the result
    handler as ``job.private_result`` (not saved).
    """
    if job_type not in Job.Type.values:
        raise ValueError(f"Unknown job type {job_type}")

    def register(scrubber: ResultScrubber) -> ResultScrubber:
        _scrubbers[job_type] = scrubber
        return scrubber

    return register


def scrubber_for(job_type: str) -> ResultScrubber | None:
    """Return the result scrubber of ``job_type``, or None."""
    return _scrubbers.get(job_type)


def handler_for(job_type: str) -> ResultHandler | None:
    """Return the result handler of ``job_type``, or None when it has none."""
    return _handlers.get(job_type)


def operation_handler(*kinds: str) -> Callable[[OperationHandler], OperationHandler]:
    """Register the decorated function as the end handler of the operations of ``kinds``."""
    unknown = set(kinds) - set(Operation.Kind.values)
    if unknown:
        raise ValueError(f"Unknown operation kinds {sorted(unknown)}")

    def register(handler: OperationHandler) -> OperationHandler:
        for kind in kinds:
            _operation_handlers[kind] = handler
        return handler

    return register


def operation_handler_for(kind: str) -> OperationHandler | None:
    """Return the end handler of the operations of ``kind``, or None when it has none."""
    return _operation_handlers.get(kind)
