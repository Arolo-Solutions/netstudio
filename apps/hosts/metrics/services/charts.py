"""What each resource chart draws, computed on the server.

``host_charts`` and ``lab_charts`` turn the series of ``series.py`` into one ready chart per
``[data-chart]`` of the pages: ``{stacked, max, format, series: [{name, role, data}], total,
empty_message}``. ``static/js/usage-charts.js`` only draws them: it gives each ``role`` its
colour, width and dash, and formats the values (``format``: ``percent`` or ``bytes``).

Roles: ``part`` (a node, a lab), ``total`` (the machine), ``limit`` (the memory limit of the
nodes of a lab), ``single`` (the only line of its chart). A line without any point is left
out. A lab stacks its nodes, so the top of the stack is the lab total (``total``, for the
tooltip); its memory limit is drawn as the band from that total up to the limit (``data``,
transparent with a dashed top edge, so the edge sits at the limit), ``limit`` holds the limit
itself for the tooltip.
"""

from typing import Any

#: The text of a chart without any point, for a fixed range and for a custom one.
NO_DATA = "No sample yet: the daemon sends one a minute."
NO_DATA_RANGE = "No sample in this period."

Points = list[list[Any]]


def has_points(points: Points | None) -> bool:
    """True when ``points`` hold at least one value."""
    return bool(points) and any(value is not None for _, value in points)


def headroom(limit: Points | None, used: Points | None) -> Points:
    """Return the band from ``used`` up to ``limit`` at each time (None where one is missing)."""
    used = used or []
    band = []
    for i, (ms, value) in enumerate(limit or []):
        total = used[i][1] if i < len(used) else None
        band.append([ms, None if value is None or total is None else max(0, value - total)])
    return band


def chart(
    data: dict,
    lines: list[dict],
    fmt: str,
    maximum: float | None = None,
    total: Points | None = None,
) -> dict:
    """Return one chart: the ``lines`` that have a point, and the text when none has."""
    series = [line for line in lines if has_points(line["data"])]
    empty = NO_DATA_RANGE if data.get("range") == "custom" else NO_DATA
    return {
        "stacked": total is not None,
        "max": maximum,
        "format": fmt,
        "series": series,
        "total": total,
        "empty_message": "" if series else empty,
    }


def host_charts(data: dict) -> dict:
    """Return the CPU, memory and disk charts of a host (``series.host_series``).

    The machine is the thick ``total`` line, each lab a ``part`` line; CPU is in % of the
    host (100 at most), memory and disk in bytes up to the size of the machine.
    """
    labs = data.get("labs") or []

    def lines(field: str) -> list[dict]:
        machine = {"name": "Machine", "role": "total", "data": data.get(field)}
        parts = [{"name": lab["name"], "role": "part", "data": lab.get(field)} for lab in labs]
        return [machine, *parts]

    return {
        "cpu": chart(data, lines("cpu"), "percent", 100),
        "memory": chart(data, lines("memory"), "bytes", data.get("memory_total") or None),
        "disk": chart(
            data,
            [{"name": "Disk used", "role": "single", "data": data.get("disk")}],
            "bytes",
            data.get("disk_total") or None,
        ),
    }


def lab_charts(data: dict) -> dict:
    """Return the stacked CPU and memory charts of a lab (``series.node_series``).

    One ``part`` per node; CPU in % of one core (no fixed maximum), memory in bytes with the
    memory limit of the nodes.
    """
    nodes = data.get("nodes") or []
    cpu = [{"name": node["name"], "role": "part", "data": node.get("cpu")} for node in nodes]
    memory = [{"name": node["name"], "role": "part", "data": node.get("memory")} for node in nodes]
    limit = data.get("memory_limit")
    memory.append(
        {
            "name": "Memory limit",
            "role": "limit",
            "data": headroom(limit, data.get("memory")),
            "limit": limit,
        }
    )
    return {
        "lab-cpu": chart(data, cpu, "percent", total=data.get("cpu") or []),
        "lab-memory": chart(data, memory, "bytes", total=data.get("memory") or []),
    }
