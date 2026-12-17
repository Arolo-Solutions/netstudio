"""What NetStudio does with the volume jobs, the end of a lab deletion and the inventory volumes.

- ``volumes.remove``: for each volume the daemon reports gone (``removed`` or
  ``absent``: a missing volume counts as removed), a ``remove_pending`` row is deleted, a
  ``clear_pending`` one shows 0 bytes until the next deploy recreates it, an orphan of the host
  is forgotten. The daemon posts the outcome of every volume even when the job fails (a volume
  in use): the ones it removed are applied all the same.
- ``lab_delete``: the lab row is deleted when every job succeeded; a failed deletion leaves
  the lab as it was, its log says why.
- Inventory: the sizes of the lab volumes (``NodeVolume.size_bytes``) and the
  orphans of the host: volumes labelled ``netstudio.lab`` that no ``NodeVolume`` row owns
  (``OrphanVolume``, rebuilt on each inventory).

Registered by ``OperationsConfig.ready()``.
"""

import logging
from typing import Any

from django.utils import timezone

from apps.daemonapi.payloads import (
    InventoryVolume,
    read_inventory_volumes,
    read_volume_outcomes,
)
from apps.daemonapi.services.inventory import inventory_consumer
from apps.hosts.models import Host, OrphanVolume
from apps.labs.models import Lab, NodeVolume, VolumeArchive
from apps.operations.handlers import operation_handler, result_handler
from apps.operations.models import Job, Operation
from apps.operations.services.volumes import remove_lab_rows

logger = logging.getLogger(__name__)


@result_handler(Job.Type.VOLUMES_REMOVE)
def apply_volumes_remove(job: Job) -> None:
    """Apply the volumes the daemon removed (see module); log the ones it could not remove."""
    operation = job.operation
    if operation.status == Operation.Status.CANCELLED:
        operation.append_log([f"Result of {job.type} ignored: the operation was cancelled."])
        return
    outcomes = read_volume_outcomes(job.result or {})
    asked = {item.get("docker_name") for item in job.payload.get("volumes", [])}
    gone = [item.docker_name for item in outcomes if item.gone and item.docker_name in asked]
    lines = [
        f"Volume {item.docker_name} not removed ({item.status.replace('_', ' ')})"
        + (f": {item.error}" if item.error else ".")
        for item in outcomes
        if not item.gone
    ]
    volumes = NodeVolume.objects.filter(docker_name__in=gone, lab__host_id=job.host_id)
    removed, _ = volumes.filter(status=NodeVolume.Status.REMOVE_PENDING).delete()
    now = timezone.now()
    cleared = volumes.filter(status=NodeVolume.Status.CLEAR_PENDING).update(
        size_bytes=0, size_seen_at=now, updated_at=now
    )
    OrphanVolume.objects.filter(host_id=job.host_id, name__in=gone).delete()
    if gone:
        lines.insert(0, f"Removed from the host: {', '.join(sorted(gone))}.")
    if cleared:
        lines.append("The cleared volume starts empty at the next start.")
    operation.append_log(lines)
    logger.info(
        "Job %s: %d volume(s) gone, %d row(s) deleted, %d cleared",
        job.pk,
        len(gone),
        removed,
        cleared,
    )


@operation_handler(Operation.Kind.LAB_DELETE)
def end_lab_delete(operation: Operation) -> None:
    """Delete the lab once its host is cleaned up; keep it when a job failed."""
    lab = Lab.objects.filter(pk=operation.lab_id).first() if operation.lab_id else None
    if lab is None:
        return
    if operation.status != Operation.Status.SUCCEEDED:
        operation.append_log([f"Lab {lab.name} was not deleted: delete it again once fixed."])
        return
    remove_lab_rows(lab, operation)


@inventory_consumer
def apply_inventory_volumes(host: Host, inventory: dict[str, list[Any]]) -> None:
    """Store the volume sizes of the labs of ``host`` and rebuild its orphan volumes."""
    reported = read_inventory_volumes(inventory)
    owned = {
        volume.docker_name: volume
        for volume in NodeVolume.objects.filter(
            lab__host=host, docker_name__in=[item.name for item in reported]
        )
    }
    now = timezone.now()
    changed = []
    orphans = []
    for item in reported:
        volume = owned.get(item.name)
        if volume is None:
            orphans.append(item)
            continue
        if item.size_bytes is None or volume.status == NodeVolume.Status.CLEAR_PENDING:
            continue
        volume.size_bytes, volume.size_seen_at, volume.updated_at = item.size_bytes, now, now
        changed.append(volume)
    NodeVolume.objects.bulk_update(changed, ["size_bytes", "size_seen_at", "updated_at"])
    # A volume a move is bringing to this host belongs to a lab still on its old host until
    # the switch: not an orphan, or someone could remove it before the lab gets there.
    moving = set(
        VolumeArchive.objects.filter(
            target_host=host,
            operation__status__in=Operation.ACTIVE_STATUSES,
        ).values_list("volume__docker_name", flat=True)
    )
    store_orphans(host, [item for item in orphans if item.name not in moving])


def store_orphans(host: Host, items: list[InventoryVolume]) -> None:
    """Rebuild the orphan volumes of ``host``: keep the ones still listed, drop the others."""
    now = timezone.now()
    current = {orphan.name: orphan for orphan in host.orphan_volumes.all()}
    for item in items:
        orphan = current.pop(item.name, None)
        values = (item.lab_id, item.size_bytes, item.ref_count)
        if orphan is None:
            OrphanVolume.objects.create(
                host=host,
                name=item.name,
                lab_id=item.lab_id,
                size_bytes=item.size_bytes,
                ref_count=item.ref_count,
                seen_at=now,
            )
            logger.info("Host %s: orphan volume %s found", host.pk, item.name)
        elif (orphan.lab_id, orphan.size_bytes, orphan.ref_count) != values:
            orphan.lab_id, orphan.size_bytes, orphan.ref_count = values
            orphan.save(update_fields=["lab_id", "size_bytes", "ref_count", "updated_at"])
    if current:
        OrphanVolume.objects.filter(pk__in=[orphan.pk for orphan in current.values()]).delete()
