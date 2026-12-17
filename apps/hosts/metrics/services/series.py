"""Time series of the charts: host CPU, memory and disk, lab CPU and memory.

Each range is read at a fixed step (1 h by minute, 24 h by 5 minutes, 7 days by 30 minutes):
the samples of a step are averaged, and a step without sample breaks the line (a ``None``
point) rather than drawing across a time the host did not report. Times are epoch
milliseconds, as ApexCharts reads them.

A lab gives one series per node besides its total, with the
memory limit of its nodes; a host gives one series per lab besides the machine; a custom range
(``from`` / ``to``) comes beside the three fixed ones.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.hosts.metrics.services.samples import KEEP_SAMPLES, bucket_start
from apps.hosts.metrics.services.usage import _unmanaged_groups
from apps.hosts.models import Host, HostSample, NodeSample
from apps.labs.models import Lab

#: The shortest custom range: a few points at one a minute.
MIN_CUSTOM = timedelta(minutes=10)


class RangeError(ValueError):
    """A custom range the charts cannot show; the message says why."""


@dataclass(frozen=True)
class Range:
    """A range of the chart selector."""

    key: str
    label: str
    span: timedelta
    step: int


RANGES = {
    "1h": Range("1h", "1 hour", timedelta(hours=1), 60),
    "24h": Range("24h", "24 hours", timedelta(hours=24), 300),
    "7d": Range("7d", "7 days", timedelta(days=7), 1800),
}
DEFAULT_RANGE = "1h"


def get_range(key: str | None) -> Range:
    """Return the range ``key``, or the default one for an unknown key."""
    return RANGES.get(key or "", RANGES[DEFAULT_RANGE])


@dataclass(frozen=True)
class Window:
    """The time a chart shows: a fixed range ending now, or a custom one."""

    key: str
    start: datetime
    end: datetime
    step: int

    def as_json(self) -> dict[str, Any]:
        """Return the keys every series answer starts with."""
        return {
            "range": self.key,
            "step": self.step,
            "from": int(self.start.timestamp() * 1000),
            "to": int(self.end.timestamp() * 1000),
        }


def _parse_time(value: str, name: str) -> datetime:
    """Return the ISO 8601 time ``value`` as an aware datetime (UTC when it has no offset)."""
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise RangeError(f"The {name} time is not a date and time.") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _custom_step(span: timedelta) -> int:
    """Return the step of a custom range: the step of the smallest fixed range that holds it."""
    for fixed in sorted(RANGES.values(), key=lambda r: r.span):
        if span <= fixed.span:
            return fixed.step
    return RANGES["7d"].step


def get_window(params: Mapping[str, str], now: datetime | None = None) -> Window:
    """Return the window of a chart request: ``?range=1h|24h|7d``, or ``?range=custom`` (or
    no range) with ``?from=&to=`` (ISO 8601).

    A custom range ends now at the latest and starts within the 7 days samples are kept;
    ``RangeError`` when its start or end is missing (the page sends them empty when they are
    not dates), its start is not before its end, or it is shorter than 10 minutes.
    """
    now = now or timezone.now()
    if params.get("range") == "custom" or params.get("from") or params.get("to"):
        if not (params.get("from") and params.get("to")):
            raise RangeError("A custom range needs a start and an end.")
        start = _parse_time(params["from"], "start")
        end = _parse_time(params["to"], "end")
        if start >= end:
            raise RangeError("The start of the period must be before its end.")
        start, end = max(start, now - KEEP_SAMPLES), min(end, now)
        if end - start < MIN_CUSTOM:
            raise RangeError(
                "The period must last at least 10 minutes within the last 7 days "
                "(samples are kept 7 days)."
            )
        return Window("custom", start, end, _custom_step(end - start))
    span = get_range(params.get("range"))
    return Window(span.key, now - span.span, now, span.step)


def _mean(values: list[float]) -> float | None:
    """Return the mean of ``values``, None for an empty list."""
    return sum(values) / len(values) if values else None


def _series(
    rows: Iterable[tuple[datetime, dict[str, float | None]]], fields: tuple[str, ...], step: int
) -> dict[str, list[list[Any]]]:
    """Average ``rows`` (time, values) per step; one ``[ms, value]`` list per field.

    A missing step between two points adds a ``[ms, None]`` point, so the chart breaks there.
    """
    buckets: dict[datetime, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for sampled_at, values in rows:
        bucket = buckets[bucket_start(sampled_at, step)]
        for field in fields:
            if values.get(field) is not None:
                bucket[field].append(float(values[field]))
    series: dict[str, list[list[Any]]] = {field: [] for field in fields}
    previous: datetime | None = None
    for start in sorted(buckets):
        if previous is not None and (start - previous).total_seconds() > step:
            gap = int((previous.timestamp() + step) * 1000)
            for field in fields:
                series[field].append([gap, None])
        ms = int(start.timestamp() * 1000)
        for field in fields:
            mean = _mean(buckets[start][field])
            series[field].append([ms, None if mean is None else round(mean, 2)])
        previous = start
    return series


def _window(key: str | Mapping[str, str] | None, now: datetime | None) -> Window:
    """Return the window of ``key``: a range key, or the query parameters of a request."""
    if isinstance(key, Mapping):
        return get_window(key, now)
    return get_window({"range": key or ""}, now)


def _by_label(rows: Iterable[tuple[str, datetime, dict[str, float | None]]]) -> dict:
    """Sum the values of the rows of one label and one time: ``{label: {time: values}}``."""
    labels: dict[str, dict[datetime, dict[str, float]]] = defaultdict(dict)
    for label, sampled_at, values in rows:
        known = labels[label].setdefault(sampled_at, {})
        for field, value in values.items():
            if value is not None:
                known[field] = known.get(field, 0) + value
    return labels


def _lab_labels(host_id: int) -> dict[str, tuple[int, str]]:
    """Return the chart label of each unmanaged lab of a host: its group, or its managed lab."""
    return {
        name: (1, managed.name if managed else root)
        for name, (root, managed) in _unmanaged_groups(host_id).items()
    }


def host_series(
    host: Host, key: str | Mapping[str, str] | None = None, now: datetime | None = None
) -> dict:
    """Return the CPU (%), memory and disk (bytes used) series of ``host`` over the range.

    ``labs`` holds one series per lab with containers on the host in the range (its nodes
    summed): CPU in percent of the host (the docker stats percent of one core divided by the
    cores), memory in bytes; NetStudio labs first, then unmanaged ones as on the Unmanaged tab.
    """
    window = _window(key, now)
    samples = list(
        HostSample.objects.filter(
            host=host, sampled_at__gte=window.start, sampled_at__lte=window.end
        ).order_by("sampled_at")
    )
    rows = (
        (
            sample.sampled_at,
            {
                "cpu": sample.cpu_percent,
                "memory": sample.memory_used_bytes,
                "disk": sample.disk_used_bytes,
            },
        )
        for sample in samples
    )
    data: dict[str, Any] = window.as_json()
    data.update(_series(rows, ("cpu", "memory", "disk"), window.step))
    last = samples[-1] if samples else None
    facts = host.host_facts
    data["memory_total"] = (last and last.memory_total_bytes) or facts.memory_total_bytes
    data["disk_total"] = (last and last.disk_total_bytes) or facts.disk_total_bytes
    data["cpu_count"] = facts.cpu_count
    data["labs"] = _host_labs(host, window, facts.cpu_count)
    return data


def _host_labs(host: Host, window: Window, cpu_count: int | None) -> list[dict]:
    """Return one series per lab of ``host`` over ``window`` (``host_series``)."""
    groups = _lab_labels(host.pk)
    totals = (
        NodeSample.objects.filter(
            host=host, sampled_at__gte=window.start, sampled_at__lte=window.end
        )
        .values("sampled_at", "lab_id", "lab__name", "lab_name")
        .annotate(cpu=Sum("cpu_percent"), memory=Sum("memory_used_bytes"))
        .order_by("sampled_at")
    )
    keys: dict[str, tuple[int, str]] = {}

    def label(row: dict) -> str:
        key = (0, row["lab__name"]) if row["lab_id"] else groups.get(row["lab_name"])
        key = key or (1, row["lab_name"])
        keys[key[1]] = key
        return key[1]

    labels = _by_label(
        (
            label(row),
            row["sampled_at"],
            {
                "cpu": row["cpu"] / cpu_count if row["cpu"] is not None and cpu_count else None,
                "memory": row["memory"],
            },
        )
        for row in totals
    )
    labs = []
    for name in sorted(labels, key=lambda n: keys[n]):
        points = sorted(labels[name].items())
        series = _series(points, ("cpu", "memory"), window.step)
        labs.append({"name": name, "unmanaged": keys[name][0] == 1, **series})
    return labs


def host_lab_series(
    host: Host, lab: str, key: str | Mapping[str, str] | None = None, now: datetime | None = None
) -> dict:
    """Return ``lab_series`` for one lab of the host Overview (``LabUse.series_key``).

    ``lab`` is ``lab:<id>`` for a NetStudio lab, ``clab:<name>,<name>`` for the containerlab labs
    of an unmanaged group (or of a hand-run group managed since); anything else has no node.
    """
    samples = NodeSample.objects.filter(host=host)
    kind, _, value = lab.partition(":")
    if kind == "lab" and value.isdigit():
        samples = samples.filter(lab_id=int(value))
    elif kind == "clab" and value:
        samples = samples.filter(lab__isnull=True, lab_name__in=value.split(","))
    else:
        samples = samples.none()
    return node_series(samples, key, now)


def lab_series(
    lab: Lab, key: str | Mapping[str, str] | None = None, now: datetime | None = None
) -> dict:
    """Return the CPU (% of one core) and memory (bytes) of the nodes of ``lab``, summed.

    ``nodes`` holds the same per node (containerlab node name); ``memory_limit`` is the sum of
    the memory limits of the nodes, None at a time a node had no limit.
    """
    return node_series(NodeSample.objects.filter(lab=lab), key, now)


def node_series(
    samples, key: str | Mapping[str, str] | None = None, now: datetime | None = None
) -> dict:
    """Return the series of ``lab_series`` for any set of node samples (a lab, a host group)."""
    window = _window(key, now)
    samples = samples.filter(sampled_at__gte=window.start, sampled_at__lte=window.end)
    totals = (
        samples.values("sampled_at")
        .annotate(
            cpu=Sum("cpu_percent"),
            memory=Sum("memory_used_bytes"),
            limit=Sum("memory_limit_bytes"),
            nodes=Count("id"),
            limited=Count("id", filter=Q(memory_limit_bytes__isnull=False)),
        )
        .order_by("sampled_at")
    )
    rows = (
        (
            row["sampled_at"],
            {
                "cpu": row["cpu"],
                "memory": row["memory"],
                "memory_limit": row["limit"] if row["limited"] == row["nodes"] else None,
            },
        )
        for row in totals
    )
    data: dict[str, Any] = window.as_json()
    data.update(_series(rows, ("cpu", "memory", "memory_limit"), window.step))
    per_node = _by_label(
        (
            row["node_name"],
            row["sampled_at"],
            {"cpu": row["cpu_percent"], "memory": row["memory_used_bytes"]},
        )
        for row in samples.values(
            "node_name", "sampled_at", "cpu_percent", "memory_used_bytes"
        ).order_by("sampled_at")
    )
    times = [point[0] for point in data["cpu"]]
    data["nodes"] = [
        {"name": name, **_aligned(per_node[name], times, window.step)} for name in sorted(per_node)
    ]
    return data


def _aligned(points: dict[datetime, dict[str, float]], times: list[int], step: int) -> dict:
    """Return the cpu and memory series of one node on the times of the total (``times``).

    The chart stacks the nodes (their sum is the total), which needs the same times in every
    series: a step the node did not report is ``None`` there.
    """
    series = _series(sorted(points.items()), ("cpu", "memory"), step)
    out = {}
    for field in ("cpu", "memory"):
        values = {ms: value for ms, value in series[field]}
        out[field] = [[ms, values.get(ms)] for ms in times]
    return out
