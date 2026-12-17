"""What NetStudio does with the result of ``host.prune``.

The summary of the operation says what was freed ("12.3 GB freed: build cache, 2 images"),
which is its title in the host activity; the log lists what was kept and why. Registered by
``OperationsConfig.ready()``.
"""

import logging
from typing import Any

from apps.operations.handlers import result_handler
from apps.operations.models import Job, Operation

logger = logging.getLogger(__name__)

GB = 1024**3
MB = 1024**2


def size_text(value: int) -> str:
    """Return a size in bytes as ``12.3 GB`` or ``150 MB``."""
    if value >= GB:
        return f"{value / GB:.1f} GB"
    if value >= MB:
        return f"{round(value / MB)} MB"
    return f"{round(value / 1024)} KB" if value >= 1024 else f"{value} B"


def _items(result: dict, key: str) -> list[dict[str, Any]]:
    """Return the objects of the list ``key`` of the result."""
    value = result.get(key)
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _plural(count: int, word: str) -> str:
    """Return ``2 images``, ``1 image``."""
    return f"{count} {word}{'' if count == 1 else 's'}"


def prune_summary(result: dict) -> tuple[str, list[str]]:
    """Return the summary of a prune result and its log lines."""
    images = _items(result, "images")
    containers = _items(result, "containers")
    removed_images = [item for item in images if item.get("status") == "removed"]
    removed_containers = [item for item in containers if item.get("status") == "removed"]
    parts = []
    if result.get("build_cache_pruned") and not result.get("build_cache_error"):
        parts.append("build cache")
    if removed_images:
        parts.append(_plural(len(removed_images), "image"))
    if removed_containers:
        parts.append(_plural(len(removed_containers), "container"))
    reclaimed = result.get("reclaimed_bytes")
    reclaimed = reclaimed if isinstance(reclaimed, int) and reclaimed > 0 else 0
    summary = f"{size_text(reclaimed)} freed: {', '.join(parts)}" if parts else "Nothing freed"
    lines = [summary + "."]
    for item in images:
        names = item.get("references") or item.get("ids") or ["image"]
        name = names[0] if isinstance(names, list) and names else "image"
        if item.get("status") == "removed":
            lines.append(f"Image {name} removed.")
        else:
            reason = "in use" if item.get("status") == "in_use" else "error"
            lines.append(f"Image {name} not removed ({reason}): {item.get('error') or ''}".strip())
    for item in containers:
        if item.get("status") != "removed":
            lines.append(f"Container {item.get('name')} not removed: {item.get('error') or ''}")
    if result.get("build_cache_error"):
        lines.append(f"Build cache not pruned: {result['build_cache_error']}")
    return summary, lines


@result_handler(Job.Type.HOST_PRUNE)
def apply_host_prune(job: Job) -> None:
    """Write what the prune freed in the operation summary and log (the host activity)."""
    if job.status != Job.Status.SUCCEEDED or not isinstance(job.result, dict):
        return
    summary, lines = prune_summary(job.result)
    Operation.objects.filter(pk=job.operation_id).update(summary=summary[:500])
    job.operation.append_log(lines)
    logger.info("Host %s: prune job %s, %s", job.host_id, job.pk, summary)
