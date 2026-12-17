"""Writing the samples and keeping their volume bounded.

- ``record_host_sample``: from the facts of a heartbeat (every 15 s), at most one a minute.
- ``record_node_samples``: from the stats report of the daemon (every minute), one row per
  running lab container, matched to its NetStudio node (container id, then lab and node name)
  or kept as a container of an unmanaged lab.
- ``compact_samples``: the minute rows older than 24 h become 5-minute averages; rows older
  than 7 days are deleted. Run every hour by Celery beat.
"""

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.db import transaction
from django.utils import timezone

from apps.hosts.metrics.payloads import ContainerStat
from apps.hosts.models import Host, HostSample, NodeSample
from apps.hosts.models.host_sample import FIVE_MINUTES, MINUTE
from apps.labs.models import Lab, Node

logger = logging.getLogger(__name__)

#: A new sample is kept when the last one of the host is older than this (one a minute; a
#: little less, so that a heartbeat a few ms early is not dropped).
SAMPLE_EVERY = timedelta(seconds=50)
#: Minute rows are kept this long, then averaged over 5 minutes.
FULL_RESOLUTION = timedelta(hours=24)
#: Samples are kept this long.
KEEP_SAMPLES = timedelta(days=7)
#: Length of a container id prefix (``docker ps``) used when a full id does not match.
SHORT_ID = 12


def record_host_sample(host: Host, now: datetime | None = None) -> HostSample | None:
    """Keep the CPU, memory and disk of the last facts of ``host``, at most once a minute.

    Return the sample, or None when the facts have none of them or a sample is recent.
    """
    now = now or timezone.now()
    facts = host.host_facts
    memory_used = _used(facts.memory_total_bytes, facts.memory_free_bytes)
    disk_used = _used(facts.disk_total_bytes, facts.disk_free_bytes)
    if facts.cpu_percent is None and memory_used is None and disk_used is None:
        return None
    if HostSample.objects.filter(host=host, sampled_at__gt=now - SAMPLE_EVERY).exists():
        return None
    return HostSample.objects.create(
        host=host,
        sampled_at=now,
        cpu_percent=facts.cpu_percent,
        memory_used_bytes=memory_used,
        memory_total_bytes=facts.memory_total_bytes,
        disk_used_bytes=disk_used,
        disk_total_bytes=facts.disk_total_bytes,
    )


def _used(total: float | None, free: float | None) -> int | None:
    """Return ``total - free`` in bytes, or None when either is missing."""
    if total is None or free is None:
        return None
    return max(0, int(total - free))


def record_node_samples(
    host: Host, stats: list[ContainerStat], now: datetime | None = None
) -> list[NodeSample]:
    """Store one sample per container of the stats report of ``host``; return them.

    A report that comes less than a minute after the previous one is dropped (a daemon
    restarted in between), so the series keep one point a minute.
    """
    now = now or timezone.now()
    if not stats:
        return []
    if NodeSample.objects.filter(host=host, sampled_at__gt=now - SAMPLE_EVERY).exists():
        return []
    labs = {lab.name: lab for lab in Lab.objects.filter(host=host).exclude(state=Lab.State.DRAFT)}
    nodes = list(Node.objects.filter(lab__in=labs.values()).select_related("lab"))
    by_id = {node.container_id: node for node in nodes if node.container_id}
    by_short = {node.container_id[:SHORT_ID]: node for node in nodes if node.container_id}
    by_name = {(node.lab_id, node.name): node for node in nodes}
    rows = []
    for stat in stats:
        node = (by_id.get(stat.id) or by_short.get(stat.id[:SHORT_ID])) if stat.id else None
        lab = node.lab if node is not None else labs.get(stat.lab)
        if node is None and lab is not None:
            node = by_name.get((lab.pk, stat.node))
        rows.append(
            NodeSample(
                host=host,
                lab=lab,
                node=node,
                lab_name=stat.lab,
                node_name=stat.node,
                container_name=stat.name,
                sampled_at=now,
                cpu_percent=stat.cpu_percent,
                memory_used_bytes=stat.memory_bytes,
                memory_limit_bytes=stat.memory_limit_bytes,
            )
        )
    return NodeSample.objects.bulk_create(rows)


# Downsampling and purge.


def bucket_start(value: datetime, seconds: int) -> datetime:
    """Return the start of the ``seconds``-long bucket that holds ``value`` (UTC epoch based)."""
    epoch = int(value.timestamp())
    return datetime.fromtimestamp(epoch - epoch % seconds, tz=UTC)


def _mean(values: Iterable[float | None]) -> float | None:
    """Return the mean of the values that are not None, or None when there is none."""
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def _mean_int(values: Iterable[int | None]) -> int | None:
    """Return the mean of the known values, rounded to an integer."""
    mean = _mean(values)
    return None if mean is None else round(mean)


@dataclass(frozen=True)
class CompactResult:
    """What ``compact_samples`` did."""

    host_rows: int
    node_rows: int
    deleted: int


def _compact_hosts(cutoff: datetime) -> int:
    """Average the minute rows of the hosts before ``cutoff`` over 5 minutes; return how many."""
    groups: dict[tuple, list[HostSample]] = defaultdict(list)
    for row in HostSample.objects.filter(period=MINUTE, sampled_at__lt=cutoff).iterator():
        groups[(row.host_id, bucket_start(row.sampled_at, FIVE_MINUTES))].append(row)
    averaged = [
        HostSample(
            host_id=host_id,
            sampled_at=start,
            period=FIVE_MINUTES,
            cpu_percent=_mean(row.cpu_percent for row in rows),
            memory_used_bytes=_mean_int(row.memory_used_bytes for row in rows),
            memory_total_bytes=_mean_int(row.memory_total_bytes for row in rows),
            disk_used_bytes=_mean_int(row.disk_used_bytes for row in rows),
            disk_total_bytes=_mean_int(row.disk_total_bytes for row in rows),
        )
        for (host_id, start), rows in groups.items()
    ]
    ids = [row.pk for rows in groups.values() for row in rows]
    HostSample.objects.bulk_create(averaged)
    HostSample.objects.filter(pk__in=ids).delete()
    return len(ids)


def _compact_nodes(cutoff: datetime) -> int:
    """Average the minute rows of the containers before ``cutoff`` over 5 minutes."""
    groups: dict[tuple, list[NodeSample]] = defaultdict(list)
    for row in NodeSample.objects.filter(period=MINUTE, sampled_at__lt=cutoff).iterator():
        key = (
            row.host_id,
            row.lab_id,
            row.node_id,
            row.lab_name,
            row.node_name,
            row.container_name,
            bucket_start(row.sampled_at, FIVE_MINUTES),
        )
        groups[key].append(row)
    averaged = [
        NodeSample(
            host_id=host_id,
            lab_id=lab_id,
            node_id=node_id,
            lab_name=lab_name,
            node_name=node_name,
            container_name=container_name,
            sampled_at=start,
            period=FIVE_MINUTES,
            cpu_percent=_mean(row.cpu_percent for row in rows),
            memory_used_bytes=_mean_int(row.memory_used_bytes for row in rows) or 0,
            memory_limit_bytes=_mean_int(row.memory_limit_bytes for row in rows),
        )
        for (host_id, lab_id, node_id, lab_name, node_name, container_name, start), rows in (
            groups.items()
        )
    ]
    ids = [row.pk for rows in groups.values() for row in rows]
    NodeSample.objects.bulk_create(averaged)
    NodeSample.objects.filter(pk__in=ids).delete()
    return len(ids)


def compact_samples(now: datetime | None = None) -> CompactResult:
    """Downsample the rows older than 24 h to 5-minute averages, delete those older than 7 days.

    Only whole 5-minute buckets are averaged (the cutoff is rounded down), so a bucket never
    gets two rows. Idempotent: averaged rows (``period`` 300) are left alone.
    """
    now = now or timezone.now()
    cutoff = bucket_start(now - FULL_RESOLUTION, FIVE_MINUTES)
    with transaction.atomic():
        deleted, _ = HostSample.objects.filter(sampled_at__lt=now - KEEP_SAMPLES).delete()
        node_deleted, _ = NodeSample.objects.filter(sampled_at__lt=now - KEEP_SAMPLES).delete()
        host_rows = _compact_hosts(cutoff)
        node_rows = _compact_nodes(cutoff)
    return CompactResult(host_rows, node_rows, deleted + node_deleted)
