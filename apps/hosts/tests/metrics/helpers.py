"""Data helpers for the metrics tests."""

from apps.hosts.metrics.payloads import ContainerStat
from apps.hosts.tests.helpers import enroll, make_host
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_app_template, make_lab, make_node, make_user

__all__ = ["enroll", "make_host", "make_user", "running_lab", "stat"]


def running_lab(host, name: str = "dc-fabric", nodes: tuple[str, ...] = ("leaf1", "leaf2")):
    """Create a running lab of ``host`` with ``nodes``, container ids ``<lab>-<node>``."""
    owner = make_user(f"owner-{name}")
    lab = make_lab(owner, host, name=name)
    template = make_app_template()
    for node in nodes:
        make_node(lab, template, name=node, container_id=f"{name}-{node}".ljust(64, "0"))
    Lab.objects.filter(pk=lab.pk).update(state=Lab.State.RUNNING)
    lab.refresh_from_db()
    return lab


def stat(lab: str, node: str, cpu: float | None = 10.0, memory: int = 1024**3, **fields):
    """Return the stats of one container, its id as ``running_lab`` gives it."""
    values = {
        "id": f"{lab}-{node}".ljust(64, "0"),
        "name": f"clab-{lab}-{node}",
        "lab": lab,
        "node": node,
        "cpu_percent": cpu,
        "memory_bytes": memory,
        "memory_limit_bytes": 2 * 1024**3,
    }
    values.update(fields)
    return ContainerStat(**values)
