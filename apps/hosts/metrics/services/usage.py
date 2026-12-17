"""Use by lab and by node: the last stats report of a host, grouped by lab.

The NetStudio labs come first, then the unmanaged labs (containerlab labs NetStudio did not
deploy), each with its nodes. Unmanaged labs are grouped as on the Unmanaged tab (``grouped_in``):
one row per group with the nodes of every grouped lab; a group taken over by Manage
shows under the name of its NetStudio lab (``managed_as``). A report older than ``STALE_AFTER``
is not shown: the daemon sends one a minute, so an older one is a host that stopped reporting.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db.models import Max
from django.utils import timezone

from apps.hosts.models import Host, NodeSample, UnmanagedLab
from apps.labs.models import Lab

#: The last report is shown while it is younger than this.
STALE_AFTER = timedelta(minutes=3)


@dataclass
class NodeUse:
    """The use of one container: CPU in percent of one core, memory used and its limit."""

    name: str
    container: str
    cpu_percent: float | None
    memory_used: int
    memory_limit: int | None

    @property
    def memory_percent(self) -> int | None:
        """Return the memory used in percent of the limit, None without a limit."""
        if not self.memory_limit:
            return None
        return min(100, round(self.memory_used / self.memory_limit * 100))


@dataclass
class LabUse:
    """The use of one lab: the sum of its nodes."""

    name: str
    lab: Lab | None
    nodes: list[NodeUse] = field(default_factory=list)
    #: Unmanaged group taken over by Manage: the NetStudio lab it was copied to.
    managed_as: Lab | None = None
    #: Unmanaged only: the containerlab labs of the group (the first one holds the topology).
    clab_labs: list[str] = field(default_factory=list)

    @property
    def also(self) -> list[str]:
        """Return the containerlab labs grouped with the first one (empty for a single lab)."""
        return self.clab_labs[1:]

    @property
    def series_key(self) -> str:
        """Return the ``?lab=`` of its chart on the host Overview (``host_lab_series``)."""
        if self.lab is not None:
            return f"lab:{self.lab.pk}"
        return "clab:" + ",".join(self.clab_labs)

    @property
    def unmanaged(self) -> bool:
        """True for a lab NetStudio did not deploy."""
        return self.lab is None

    @property
    def cpu_percent(self) -> float | None:
        """Return the CPU of the nodes, summed; None when no node has one yet."""
        known = [node.cpu_percent for node in self.nodes if node.cpu_percent is not None]
        return sum(known) if known else None

    @property
    def memory_used(self) -> int:
        """Return the memory used by the nodes, summed."""
        return sum(node.memory_used for node in self.nodes)


@dataclass(frozen=True)
class UsageReport:
    """The last report of a host, by lab, and when it came (None: no recent report)."""

    sampled_at: datetime | None
    labs: list[LabUse]


def _latest(samples) -> datetime | None:
    """Return the time of the last report among ``samples``, when it is recent enough."""
    latest = samples.aggregate(latest=Max("sampled_at"))["latest"]
    if latest is None or timezone.now() - latest > STALE_AFTER:
        return None
    return latest


def _unmanaged_groups(host_id: int) -> dict[str, tuple[str, Lab | None]]:
    """Return, for each unmanaged lab of a host, the name of its group and its managed lab.

    The group is the lab it is ``grouped_in``, else itself; the managed lab is the
    ``managed_as`` of the group (every lab of a group is marked when it is managed).
    """
    rows = UnmanagedLab.objects.filter(host_id=host_id).select_related(
        "managed_as", "grouped_in__managed_as"
    )
    groups = {}
    for row in rows:
        root = row.grouped_in or row
        groups[row.name] = (root.name, root.managed_as or row.managed_as)
    return groups


def _group(samples, groups: dict[str, tuple[str, Lab | None]] | None = None) -> list[LabUse]:
    """Group samples by lab: NetStudio labs by name, then unmanaged labs by group.

    ``groups`` maps an unmanaged lab name to its group and managed lab (``_unmanaged_groups``);
    a lab missing from it is a group of its own.
    """
    groups = groups or {}
    labs: dict[tuple[int, str], LabUse] = {}
    for sample in samples.select_related("lab").order_by("lab_name", "node_name"):
        if sample.lab_id:
            key = (0, sample.lab.name)
            use = labs.setdefault(key, LabUse(name=key[1], lab=sample.lab))
        else:
            root, managed = groups.get(sample.lab_name, (sample.lab_name, None))
            key = (1, managed.name if managed else root)
            use = labs.setdefault(key, LabUse(name=key[1], lab=None, managed_as=managed))
            if root not in use.clab_labs:
                use.clab_labs.insert(0, root)
            if sample.lab_name not in use.clab_labs:
                use.clab_labs.append(sample.lab_name)
        use.nodes.append(
            NodeUse(
                name=sample.node_name,
                container=sample.container_name,
                cpu_percent=sample.cpu_percent,
                memory_used=sample.memory_used_bytes,
                memory_limit=sample.memory_limit_bytes,
            )
        )
    return [labs[key] for key in sorted(labs)]


def host_usage(host: Host) -> UsageReport:
    """Return the use by lab of the last stats report of ``host``."""
    samples = NodeSample.objects.filter(host=host)
    latest = _latest(samples)
    if latest is None:
        return UsageReport(None, [])
    groups = _unmanaged_groups(host.pk)
    return UsageReport(latest, _group(samples.filter(sampled_at=latest), groups))


def lab_usage(lab: Lab) -> UsageReport:
    """Return the use of the nodes of ``lab`` in the last stats report of its host."""
    if lab.host_id is None:
        return UsageReport(None, [])
    latest = _latest(NodeSample.objects.filter(host_id=lab.host_id))
    if latest is None:
        return UsageReport(None, [])
    labs = _group(NodeSample.objects.filter(lab=lab, sampled_at=latest))
    return UsageReport(latest, labs)
