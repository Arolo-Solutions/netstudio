"""What NetStudio does with the result of ``config.save``.

The result lists the nodes asked for, each with its saved configuration in base64 or the error
of its extraction (a failure on one node does not fail the others)::

    {"nodes": [{"name": "spine1", "content": "<base64>"},
               {"name": "leaf1", "error": "container exited"}]}

Each configuration becomes a new ``NodeConfig`` version when it differs from the latest one
(``add_version``): origin ``manual`` with the comment of the user for an extraction on demand
(``config_extract``), ``stop`` for the extraction of a stop, a pause or an Apply now.
A node asked for but not reported, an empty or unreadable configuration, or a version refused
by ``add_version`` counts as failed. The failed nodes and
their errors are stored in the operation options (``FAILED_OPTION``), where Apply now, a stop
and a pause read them (``apps.operations.services.redeploy``, ``labs.after_stop_extraction``:
the operation waits for the user) and the dialog of the next Apply now finds them
(``apply_now_preview``). An extraction on demand where no node gave a
configuration fails, with the errors as its summary.

The format is in ``tests/contract/configs.json`` (daemon side: ``daemon/internal/jobs/configs.go``).
Registered by ``OperationsConfig.ready()``.
"""

import base64
import binascii
import logging
from typing import Any

from apps.labs.models import NodeConfig
from apps.labs.services.configs import ConfigRefused, add_version
from apps.operations.handlers import result_handler
from apps.operations.models import Job, Operation

logger = logging.getLogger(__name__)

#: Key of the operation options: ``{node name: error}`` of the nodes whose extraction failed.
FAILED_OPTION = "extract_failed"


def _reported(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the reported nodes by name; entries without a name are ignored."""
    items = result.get("nodes")
    if not isinstance(items, list):
        return {}
    return {
        item["name"]: item
        for item in items
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }


def _content(item: dict[str, Any]) -> bytes:
    """Return the decoded configuration of a reported node; raise ``ValueError`` if none."""
    error = item.get("error")
    if error:
        raise ValueError(str(error))
    content = item.get("content")
    if not isinstance(content, str) or not content:
        raise ValueError("no configuration returned")
    try:
        return base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("the configuration is not valid base64") from exc


#: Operation kinds that ask the user what to do when an extraction fails.
ASKS_ON_FAILURE = (
    Operation.Kind.LAB_REDEPLOY,
    Operation.Kind.LAB_STOP,
    Operation.Kind.LAB_PAUSE,
)


def _origin(operation: Operation) -> tuple[str, str]:
    """Return the origin and the comment of the versions extracted by ``operation``."""
    if operation.kind == Operation.Kind.CONFIG_EXTRACT:
        return NodeConfig.Origin.MANUAL, (operation.options or {}).get("comment") or ""
    return NodeConfig.Origin.STOP, f"Extracted by {operation.get_kind_display().lower()}"


def _after_extraction(operation: Operation, saved: int = 0) -> None:
    """Hand a stop, a pause or an Apply now on to what follows its extraction.

    An extraction on demand (``config_extract``) where every node failed ends failed. A Stop
    node whose node failed ends failed before its stop job: the node keeps running with the
    changes not saved, and the user stops it again without the extraction.
    """
    failed = operation.options.get(FAILED_OPTION) or {}
    errors = "; ".join(f"{name}: {failed[name]}" for name in sorted(failed))
    if operation.kind == Operation.Kind.CONFIG_EXTRACT:
        if failed and not saved:
            operation.finish(Operation.Status.FAILED, f"No configuration extracted ({errors})")
    elif operation.kind == Operation.Kind.NODE_STOP:
        if failed and operation.is_active:
            summary = (
                f"No configuration extracted ({errors}): nothing was stopped. Stop again"
                " without the extraction to stop anyway."
            )
            operation.append_log([summary])
            operation.finish(Operation.Status.FAILED, summary)
    elif operation.kind == Operation.Kind.LAB_REDEPLOY:
        from apps.operations.services.redeploy import after_extraction  # it imports this module

        after_extraction(operation)
    elif operation.kind in ASKS_ON_FAILURE:
        from apps.operations.services.labs import after_stop_extraction

        after_stop_extraction(operation, failed)


def _job_failed(job: Job, operation: Operation) -> None:
    """A ``config.save`` job that failed as a whole: every node asked for failed.

    For a stop, a pause or an Apply now the operation then waits for the user, who stops
    anyway or cancels, instead of failing with the lab half stopped.
    """
    if operation.kind not in ASKS_ON_FAILURE or not operation.is_active:
        return
    error = (job.error or f"{job.type} failed")[:300]
    failed = {name: error for name in job.payload.get("nodes") or []}
    operation.append_log([f"Extraction failed for {name}: {error}" for name in sorted(failed)])
    operation.options = {**(operation.options or {}), FAILED_OPTION: failed}
    operation.save(update_fields=["options", "updated_at"])
    _after_extraction(operation)


@result_handler(Job.Type.CONFIG_SAVE)
def apply_config_save(job: Job) -> None:
    """Store the extracted configurations and record the nodes that failed.

    A failed job stores nothing; a stop, a pause or an Apply now then waits for the user
    (``_job_failed``), other operations fail. The results of a cancelled operation are
    ignored.
    """
    operation = job.operation
    if operation.lab is None:
        return
    if operation.status == Operation.Status.CANCELLED:
        operation.append_log([f"Result of {job.type} ignored: the operation was cancelled."])
        return
    if job.status != Job.Status.SUCCEEDED:
        _job_failed(job, operation)
        return
    lab = operation.lab
    reported = _reported(job.result or {})
    asked = job.payload.get("nodes") or sorted(reported)
    nodes = {node.name: node for node in lab.nodes.select_related("template")}
    origin, comment = _origin(operation)
    failed: dict[str, str] = {}
    lines = []
    saved = 0
    for name in asked:
        node = nodes.get(name)
        if node is None:
            lines.append(f"Configuration of {name} ignored: no such node in the lab.")
            continue
        item = reported.get(name)
        try:
            if item is None:
                raise ValueError("not reported by the daemon")
            added = add_version(node, _content(item), origin, user=operation.user, comment=comment)
        except (ValueError, ConfigRefused) as exc:
            failed[name] = str(exc)[:300]
            lines.append(f"Extraction failed for {name}: {failed[name]}")
            continue
        saved += 1
        version = added.config.version
        lines.append(
            f"Configuration of {name} saved as v{version}."
            if added.created
            else f"Configuration of {name} unchanged (v{version})."
        )
    operation.append_log(lines)
    operation.options = {**(operation.options or {}), FAILED_OPTION: failed}
    operation.save(update_fields=["options", "updated_at"])
    logger.info("Operation %s: %d configuration(s) failed to extract", operation.pk, len(failed))
    _after_extraction(operation, saved=saved)
