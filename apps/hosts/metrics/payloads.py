"""Reading the stats report of the daemon (``POST /daemon/v1/stats``).

The contract is ``tests/contract/stats.json``: ``{"containers": [{id, name, lab, node,
cpu_percent, memory_bytes, memory_limit_bytes}]}``, ``cpu_percent`` and
``memory_limit_bytes`` optional.
"""

from dataclasses import dataclass
from typing import Any

from apps.daemonapi.payloads import BadPayload

#: Most containers read from one report.
MAX_CONTAINERS = 2000


@dataclass(frozen=True)
class ContainerStat:
    """The use of one running containerlab container."""

    id: str
    name: str
    lab: str
    node: str
    cpu_percent: float | None
    memory_bytes: int
    memory_limit_bytes: int | None


def _text(item: dict[str, Any], key: str, limit: int, *, required: bool = False) -> str:
    """Return ``item[key]`` as a string cut to ``limit``; missing gives ``""``."""
    value = item.get(key)
    if value is None or value == "":
        if required:
            raise BadPayload(f"'{key}' is required.")
        return ""
    if not isinstance(value, str):
        raise BadPayload(f"'{key}' must be a string.")
    return value[:limit]


def _count(item: dict[str, Any], key: str, *, required: bool = False) -> int | None:
    """Return ``item[key]`` as a non-negative integer; missing gives None."""
    value = item.get(key)
    if value is None:
        if required:
            raise BadPayload(f"'{key}' must be a non-negative integer.")
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BadPayload(f"'{key}' must be a non-negative integer.")
    return value


def read_stats(data: dict[str, Any]) -> list[ContainerStat]:
    """Read a stats report; raise ``BadPayload`` with a message for the daemon log."""
    items = data.get("containers")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise BadPayload("'containers' must be a list.")
    if len(items) > MAX_CONTAINERS:
        raise BadPayload(f"At most {MAX_CONTAINERS} containers per report.")
    stats = []
    for item in items:
        if not isinstance(item, dict):
            raise BadPayload("Each item of 'containers' must be an object.")
        cpu = item.get("cpu_percent")
        if cpu is not None and (isinstance(cpu, bool) or not isinstance(cpu, int | float)):
            raise BadPayload("'cpu_percent' must be a number.")
        name = _text(item, "name", 255)
        stats.append(
            ContainerStat(
                id=_text(item, "id", 64),
                name=name,
                lab=_text(item, "lab", 128, required=True),
                node=_text(item, "node", 128) or name[:128],
                cpu_percent=max(0.0, float(cpu)) if cpu is not None else None,
                memory_bytes=_count(item, "memory_bytes", required=True),
                memory_limit_bytes=_count(item, "memory_limit_bytes") or None,
            )
        )
    return stats
