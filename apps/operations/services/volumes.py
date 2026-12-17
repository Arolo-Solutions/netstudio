"""Volumes and lab deletion: clear, removal after a topology save, delete a lab.

Every deletion of volume data is a ``volumes.remove`` job, so that it waits in the host
queue while the host is offline and runs when it comes back.

- ``clear_volume``: operation ``volume_clear``; the volume is ``clear_pending`` until the next
  deploy recreates it empty (``lab.deploy`` with ``recreate``).
- ``queue_volume_removal``: called by ``save_topology`` when volumes left the topology
  (``remove_pending``). A volume never created on the host has nothing to remove: its row is
  deleted at once. When another operation is active on the lab, the removal waits: the next
  save or the next start (``removal_jobs``) queues it.
- ``delete_lab``: operation ``lab_delete`` with ``lab.destroy`` (leftovers) and
  ``volumes.remove`` (every volume created on the host); the end handler deletes the ``Lab``
  row when they succeed. A draft lab with nothing on the host is deleted at once.
- ``remove_orphan_volume``: an administrator removes a volume of the host no lab owns.

What the daemon reports is applied by ``apps.operations.volume_results``.
"""

import logging
from collections.abc import Iterable
from typing import Any

from django.db import transaction
from django.db.models import QuerySet

from apps.hosts.models import Host, OrphanVolume
from apps.labs.models import Lab, NodeConfig, NodeVolume
from apps.operations.models import Job, Operation
from apps.operations.services.labs import (
    LabActionRefused,
    LabBusy,
    _check_admin,
    _check_idle,
    _check_state,
    _check_write,
    _create,
    _lock,
    active_operation,
    destroy_blocker,
    destroy_payload,
)
from apps.operations.services.operations import create_operation

logger = logging.getLogger(__name__)

#: Lab states in which volumes can be cleared and the lab deleted.
EDITABLE = (Lab.State.DRAFT, Lab.State.STOPPED)


class VolumeActionRefused(LabActionRefused):
    """The volume cannot be cleared or removed now; the message says why."""


def volumes_payload(names: Iterable[str]) -> dict[str, Any]:
    """Return the payload of ``volumes.remove`` (``tests/contract/labs.json``)."""
    return {"volumes": [{"docker_name": name} for name in names]}


def volume_label(volume: NodeVolume) -> str:
    """Return ``node:volume``, the name of a volume shown to the user."""
    owner = volume.node.name if volume.node_id else "removed node"
    return f"{owner}:{volume.name}"


def on_host(volumes: QuerySet[NodeVolume]) -> QuerySet[NodeVolume]:
    """Return the ``volumes`` created on the host at least once (data may be there)."""
    return volumes.filter(created_on_host_at__isnull=False)


# Clear.


def clear_volume(volume: NodeVolume, user) -> Operation:
    """Delete the data of ``volume`` (Clear): operation ``volume_clear``.

    The lab must be stopped or draft, with no operation in progress. The volume becomes
    ``clear_pending`` at once: even if the job cannot run before the next start, the deploy
    recreates it empty. Raises ``VolumeActionRefused``, ``LabBusy`` or ``PermissionDenied``.
    """
    lab = volume.lab
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        locked = (
            NodeVolume.objects.select_for_update(of=("self",))
            .select_related("node")
            .get(pk=volume.pk)
        )
        label = volume_label(locked)
        _check_state(lab, EDITABLE, f"clear {label}")
        _check_idle(lab)
        if locked.node_id is None or locked.status == NodeVolume.Status.REMOVE_PENDING:
            raise VolumeActionRefused(f"Volume {label} was removed from the topology.")
        if locked.status == NodeVolume.Status.CLEAR_PENDING:
            raise VolumeActionRefused(
                f"Volume {label} is already cleared: it starts empty at the next start."
            )
        if locked.created_on_host_at is None:
            raise VolumeActionRefused(
                f"Volume {label} is not on {lab.host.name} yet: nothing to clear."
            )
        locked.status = NodeVolume.Status.CLEAR_PENDING
        locked.save(update_fields=["status", "updated_at"])
        jobs = [(Job.Type.VOLUMES_REMOVE, volumes_payload([locked.docker_name]))]
        options = {"volumes": [locked.docker_name], "labels": [label]}
        operation = _create(Operation.Kind.VOLUME_CLEAR, lab, user, jobs, options)
    volume.status = locked.status
    logger.info("Lab %s: clear of volume %s queued (operation %s)", lab.pk, label, operation.pk)
    return operation


# Removal after a topology save.


def removal_jobs(lab: Lab) -> list[tuple[str, dict[str, Any]]]:
    """Return the ``volumes.remove`` job of the removed volumes of ``lab`` still on the host.

    Empty when there is none. Used by the removal after a save and by a start, which removes
    them first when the save could not (another operation was in progress).
    """
    names = list(
        on_host(lab.volumes.filter(status=NodeVolume.Status.REMOVE_PENDING))
        .order_by("id")
        .values_list("docker_name", flat=True)
    )
    return [(Job.Type.VOLUMES_REMOVE, volumes_payload(names))] if names else []


def queue_volume_removal(lab: Lab, user) -> Operation | None:
    """Remove from the host the volumes that left the topology of ``lab``.

    Run inside the transaction of ``save_topology``, which holds the lab row. Rows never
    created on the host are deleted at once. Return the ``volume_remove`` operation, or None
    when there is nothing to remove or another operation is in progress (the next save or start
    queues the removal then).
    """
    never_created = lab.volumes.filter(
        status=NodeVolume.Status.REMOVE_PENDING, created_on_host_at__isnull=True
    )
    deleted, _ = never_created.delete()
    if deleted:
        logger.info("Lab %s: %s removed volume(s) never created on the host", lab.pk, deleted)
    jobs = removal_jobs(lab)
    if not jobs:
        return None
    current = active_operation(lab)
    if current is not None:
        logger.info(
            "Lab %s: volume removal waits for operation %s (next save or start)",
            lab.pk,
            current.pk,
        )
        return None
    names = [item["docker_name"] for item in jobs[0][1]["volumes"]]
    try:
        operation = _create(Operation.Kind.VOLUME_REMOVE, lab, user, jobs, {"volumes": names})
    except LabBusy:
        logger.info("Lab %s: volume removal waits for another operation", lab.pk)
        return None
    logger.info("Lab %s: removal of volumes %s queued (operation %s)", lab.pk, names, operation.pk)
    return operation


# Delete a lab.


def delete_jobs(lab: Lab) -> list[tuple[str, dict[str, Any]]]:
    """Return the jobs of the deletion of ``lab``.

    ``lab.destroy`` for a lab deployed before (stopped: something may be left, a force stop
    not cleaned up), unless a lab started by hand has its name on the host (``destroy_blocker``:
    its containers would go too), then ``volumes.remove`` for every volume created on the host.
    """
    jobs: list[tuple[str, dict[str, Any]]] = []
    if (lab.state == Lab.State.STOPPED or lab.cleanup_pending) and not destroy_blocker(lab):
        jobs.append((Job.Type.LAB_DESTROY, destroy_payload(lab)))
    names = list(on_host(lab.volumes.all()).order_by("id").values_list("docker_name", flat=True))
    if names:
        jobs.append((Job.Type.VOLUMES_REMOVE, volumes_payload(names)))
    return jobs


def waiting_on_host(operation: Operation | None) -> bool:
    """Return whether ``operation`` only waits for its host: a force stop or a deletion none of
    whose jobs a daemon has taken yet (the host is offline or in maintenance)."""
    if operation is None or operation.kind not in REPLACEABLE_KINDS:
        return False
    return not operation.jobs.exclude(status=Job.Status.QUEUED).exists()


#: Lab operations a deletion may replace while they wait for their host: a force
#: stop (``Delete`` does its cleanup), a deletion (``forget``).
REPLACEABLE_KINDS = (Operation.Kind.LAB_FORCE_STOP, Operation.Kind.LAB_DELETE)


def can_forget(lab: Lab) -> bool:
    """Return whether ``lab`` may be deleted without its host: the host is not online."""
    return lab.host.status != Host.Status.ONLINE


def deletion_replaces(lab: Lab, operation: Operation | None) -> bool:
    """Return whether a deletion of ``lab`` replaces ``operation``, its operation in progress:
    a force stop waiting for its host, or (host not online, ``forget``) a waiting deletion."""
    return waiting_on_host(operation) and (
        can_forget(lab) or operation.kind == Operation.Kind.LAB_FORCE_STOP
    )


def delete_lab(lab: Lab, user, forget: bool = False) -> Operation:
    """Delete ``lab``: operation ``lab_delete``, the lab row goes when it succeeds.

    Only a stopped or draft lab, with no operation in progress. The jobs wait in the host
    queue while the host is offline. A lab with nothing on its host (draft) is deleted at once
    and the operation recorded as succeeded. Admin access on the lab only (owner,
    administrators, admin shares). Raises ``LabActionRefused`` (``LabBusy``) or
    ``PermissionDenied``.

    A force stop still waiting for the host is replaced (cancelled): the deletion destroys the
    lab anyway. ``forget`` (host not online only) deletes the lab at once without its host:
    nothing is sent to the daemon, a waiting deletion is replaced too, and the log names what
    may be left on the host (containers ``clab-<lab>-*``, the volumes).
    """
    _check_admin(lab, user)
    lab_id = lab.pk  # ``lab.delete()`` clears it when the lab goes at once
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, EDITABLE, "delete it: stop it first")
        if forget and not can_forget(lab):
            raise LabActionRefused(
                f"{lab.host.name} is online: delete {lab.name} normally, its daemon cleans up."
            )
        current = active_operation(lab)
        if waiting_on_host(current) and (forget or current.kind == Operation.Kind.LAB_FORCE_STOP):
            reason = f"Replaced by the deletion of {lab.name}."
            current.append_log([reason])
            current.finish(Operation.Status.CANCELLED, reason)
        _check_idle(lab)
        jobs = [] if forget else delete_jobs(lab)
        leftovers = lab.state == Lab.State.STOPPED or lab.cleanup_pending
        skipped = destroy_blocker(lab) if leftovers and not forget else ""
        left = list(on_host(lab.volumes.all()).order_by("id").values_list("docker_name", flat=True))
        names = [
            item["docker_name"] for _type, payload in jobs for item in payload.get("volumes", [])
        ]
        options = {"lab_name": lab.name, "volumes": names}
        if forget:
            options["forgotten"] = True
        operation = _create(Operation.Kind.LAB_DELETE, lab, user, jobs, options)
        if skipped:
            operation.append_log([f"Removal of the containers skipped. {skipped}"])
        if forget:
            lines = [
                f"Deleted without {lab.host.name} ({lab.host.get_status_display().lower()}):"
                " nothing was sent to its daemon."
            ]
            if leftovers:
                lines.append(
                    f"Containers clab-{lab.name}-* may be left on {lab.host.name}: remove them"
                    " by hand (they show as an unmanaged lab once the daemon is back)."
                )
            if left:
                lines.append(f"Volumes left on {lab.host.name}: {', '.join(left)}.")
            operation.append_log(lines)
            operation.finish(Operation.Status.SUCCEEDED)
            remove_lab_rows(lab, operation)
        elif not jobs:
            operation.append_log(["Nothing of the lab on the host."])
            operation.finish(Operation.Status.SUCCEEDED)
            remove_lab_rows(lab, operation)
    logger.info("Lab %s (%s): deletion queued (operation %s)", lab_id, lab.name, operation.pk)
    return operation


def remove_lab_rows(lab: Lab, operation: Operation) -> None:
    """Delete ``lab`` and everything it owns from the database, with its configuration files.

    Nodes, links, forwards (their host ports), volumes, shares and saved configurations go with
    it (CASCADE); the operations keep their history with an empty lab. The files of the saved
    configurations are deleted once the transaction commits.
    """
    name = lab.name
    files = [
        config.file
        for config in NodeConfig.objects.filter(node__lab=lab).exclude(file="")
        if config.file
    ]
    lab.delete()
    operation.lab = None
    operation.summary = f"Lab {name} deleted."
    Operation.objects.filter(pk=operation.pk).update(summary=operation.summary)
    operation.append_log([f"Lab {name} deleted."])

    def delete_files() -> None:
        for file in files:
            try:
                file.storage.delete(file.name)
            except OSError:
                logger.exception("Configuration file %s of the deleted lab not removed", file.name)

    transaction.on_commit(delete_files)
    logger.info("Lab %s deleted (operation %s)", name, operation.pk)


# Orphan volumes of a host.


def orphan_removal(host: Host, name: str) -> Operation | None:
    """Return the removal of the orphan volume ``name`` in progress on ``host``, if any."""
    return (
        Operation.objects.filter(
            host=host,
            lab__isnull=True,
            kind=Operation.Kind.VOLUME_REMOVE,
            status__in=Operation.ACTIVE_STATUSES,
            options__volumes__contains=[name],
        )
        .order_by("-id")
        .first()
    )


def remove_orphan_volume(host: Host, name: str, user) -> Operation:
    """Remove a volume of ``host`` that no lab owns: operation ``volume_remove``.

    Administrators only (the host page). Refused when the volume is not listed as an orphan or
    its removal is already queued. The job waits in the host queue while the host is offline.
    """
    with transaction.atomic():
        Host.objects.select_for_update().get(pk=host.pk)
        orphan = OrphanVolume.objects.filter(host=host, name=name).first()
        if orphan is None:
            raise VolumeActionRefused(f"{name} is not an orphan volume of {host.name}.")
        if orphan_removal(host, name) is not None:
            raise VolumeActionRefused(f"The removal of {name} is already queued.")
        operation = create_operation(
            Operation.Kind.VOLUME_REMOVE,
            host=host,
            user=user,
            jobs=[(Job.Type.VOLUMES_REMOVE, volumes_payload([name]))],
            options={"volumes": [name], "orphan": True},
        )
        who = user.get_username() if user is not None else "NetStudio"
        operation.append_log([f"Removal of the orphan volume {name} asked by {who}."])
    logger.info("Host %s: removal of orphan volume %s queued", host.pk, name)
    return operation
