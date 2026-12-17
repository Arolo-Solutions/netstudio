"""Unmanaged labs of a host: grouping of the labs started by hand (Manage).

A containerlab lab started by hand may be one part of a bigger topology: on a lab host,
``multivendor-r4`` and ``multivendor-r5`` run one node each, and both nodes are declared in
``/opt/lab/topology.clab.yml``, the file of ``multivendor``. Rule: an unmanaged lab whose
nodes all appear in the topology file of another unmanaged lab of the host is grouped in it.
The host page shows one row per group, with one Manage.
"""

import logging

from apps.hosts.models import Host, UnmanagedLab

logger = logging.getLogger(__name__)


def group_unmanaged(host: Host) -> None:
    """Set ``grouped_in`` on the unmanaged labs of ``host`` (see the module).

    The lab whose topology file declares the most nodes takes the others first (then by
    name), so that the result is the same at each inventory and a lab is never both grouped
    and the head of a group.
    """
    labs = list(host.unmanaged_labs.all())
    order = sorted(labs, key=lambda lab: (-len(lab.topology_nodes), lab.name))
    head_of: dict[int, int | None] = {}
    for lab in order:
        if lab.pk in head_of:
            continue
        head_of[lab.pk] = None
        declared = set(lab.topology_nodes)
        if not declared:
            continue
        for other in order:
            names = set(other.node_names)
            if other.pk not in head_of and names and names <= declared:
                head_of[other.pk] = lab.pk
    for lab in labs:
        if lab.grouped_in_id != head_of[lab.pk]:
            lab.grouped_in_id = head_of[lab.pk]
            lab.save(update_fields=["grouped_in", "updated_at"])
            if lab.grouped_in_id:
                logger.info("Host %s: unmanaged lab %s grouped", host.pk, lab.name)


def unmanaged_rows(host: Host) -> list[UnmanagedLab]:
    """Return the rows of the Unmanaged tab: the labs not grouped in another one.

    Each row carries ``group``, the labs grouped in it, by name.
    """
    labs = list(host.unmanaged_labs.select_related("managed_as").order_by("name"))
    rows = [lab for lab in labs if lab.grouped_in_id is None]
    for row in rows:
        row.group = [lab for lab in labs if lab.grouped_in_id == row.pk]
    return rows
