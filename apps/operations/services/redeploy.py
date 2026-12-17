"""Apply now: redeploy a lab to apply its pending port forward changes.

One ``lab_redeploy`` operation runs, in order: ``config.save`` (when the user keeps the
extraction checked and a node extracts), ``lab.destroy``, then the jobs of a start
(``images.ensure``, ``lab.deploy``, ``lab.inspect``).

The destroy and start jobs are created only once the extraction is over
(``Operation.MORE_JOBS_OPTION`` keeps the operation open meanwhile):

- every node extracted: they are created at once by the ``config.save`` result handler
  (``after_extraction``);
- a node failed: the operation waits in ``waiting_user`` with the failed nodes; the lab page
  asks the user to go on without them (``go_on_without_configs``) or to cancel
  (``cancel_after_extraction``, nothing destroyed). A stop and a pause wait the same way
  (``labs.after_stop_extraction``) and get the same answers;
- with the lab setting "Update images at start" on and registry images, the Celery task
  ``check_image_updates`` pulls the new versions first (``continue_redeploy``), while the lab
  still runs.

The lab stays as it is during the extraction, goes ``stopping`` when the destroy job is created,
``stopped`` then ``deploying`` when the destroy succeeds (``destroyed``), and gets ``running`` or
``degraded`` from the inspect. A failure after the extraction leaves it ``failed`` with the
rules as written (no rollback). Users and teams the lab is shared with are notified when the
operation starts (``NOTIFIED_OPTION``).
"""

import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.core import events
from apps.core.edition import call
from apps.labs.models import Lab
from apps.labs.services import forwards
from apps.labs.services.addressing import lock_host
from apps.labs.services.apply_now import APPLYABLE
from apps.operations.config_results import ASKS_ON_FAILURE, FAILED_OPTION
from apps.operations.models import Operation
from apps.operations.services.labs import (
    LabActionRefused,
    _allocate_addresses,
    _check_host_online,
    _check_idle,
    _check_state,
    _check_valid,
    _check_write,
    _config_save,
    _create,
    _lock,
    active_operation,
    configs_log,
    go_on_stop,
    start_jobs,
)
from apps.operations.services.operations import add_jobs
from apps.operations.services.updates import PULL_ALL, lab_images, update_choice

logger = logging.getLogger(__name__)

#: Key of the operation options: ids of the users notified when the redeploy started.
NOTIFIED_OPTION = "notified"


def recipients(lab: Lab, user=None) -> list[User]:
    """Return the people to notify of a redeploy of ``lab``: everyone it is shared with.

    Users of the shares, members of the shared teams and the owner, without ``user`` (who
    asked for it), by user name. A lab shared with everyone (``Lab.everyone_access``) notifies
    every active user with a role.
    """
    users = User.objects.filter(is_active=True)
    if lab.everyone_access:
        users = users.filter(Q(pk=lab.owner_id) | Q(groups__isnull=False))
    else:
        users = users.filter(
            Q(pk=lab.owner_id)
            | Q(lab_shares__lab=lab)
            | Q(team_memberships__team__lab_shares__lab=lab)
        )
    if user is not None:
        users = users.exclude(pk=user.pk)
    return list(users.distinct().order_by("username"))


def _notify(operation: Operation, lab: Lab, user) -> None:
    """Record who is notified of the redeploy, in the options and the log."""
    people = recipients(lab, user)
    operation.options[NOTIFIED_OPTION] = [person.pk for person in people]
    operation.save(update_fields=["options", "updated_at"])
    if people:
        names = ", ".join(person.get_full_name() or person.get_username() for person in people)
        operation.append_log([f"Notified: {names.rstrip('.')}. Their sessions are cut too."])


def redeploy_lab(lab: Lab, user, *, extract_configs: bool = True) -> Operation:
    """Apply the pending port forward changes of ``lab`` now: ``lab_redeploy``.

    Checked at once: write access, a deployed lab (running, degraded or paused) with pending
    changes, no other operation, host online, topology valid. A paused lab is not extracted
    (its nodes are stopped). Raises ``LabActionRefused`` (``LabBusy``) or ``PermissionDenied``.
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, APPLYABLE, "apply the port forward changes")
        if not lab.pending_forward_changes:
            raise LabActionRefused(f"{lab.name} has no pending port forward change.")
        _check_idle(lab)
        host = lock_host(lab.host)
        lab.host = host
        _check_host_online(host, "apply the changes")
        if lab.state == Lab.State.PAUSED:
            # It ends running: checked as a start.
            call(settings.EDITION.start_check, lab, user, False)
        _allocate_addresses(lab, host)
        _check_valid(lab)
        extract = extract_configs and lab.state != Lab.State.PAUSED
        jobs = _config_save(lab) if extract else []
        options = {
            "extract_configs": bool(jobs),
            "update_images": update_choice(lab, None),
            Operation.MORE_JOBS_OPTION: bool(jobs),
        }
        operation = _create(Operation.Kind.LAB_REDEPLOY, lab, user, jobs, options)
        _notify(operation, lab, user)
        if not jobs:
            _continue(operation, lab)
    logger.info("Lab %s redeploy queued (operation %s)", lab.pk, operation.pk)
    return operation


def _continue(operation: Operation, lab: Lab) -> None:
    """Go on after the extraction: image updates first when the lab setting wants them.

    Called with the lab row locked. The updates run in the Celery task ``check_image_updates``
    (``continue_redeploy``); otherwise the destroy and start jobs are created now.
    """
    if operation.options.get("update_images") == PULL_ALL and lab_images(lab):
        operation.options[Operation.MORE_JOBS_OPTION] = True
        operation.status = Operation.Status.RUNNING
        operation.started_at = operation.started_at or timezone.now()
        operation.save(update_fields=["options", "status", "started_at", "updated_at"])
        operation_id = operation.pk
        transaction.on_commit(lambda: _queue_update_check(operation_id))
        return
    _add_rest(operation, lab)


def _queue_update_check(operation_id: int) -> None:
    """Queue the image updates of a redeploy (``apps.operations.tasks``)."""
    from apps.operations.tasks import check_image_updates  # the tasks import this module

    check_image_updates.delay(operation_id)


def _add_rest(operation: Operation, lab: Lab) -> None:
    """Create the destroy and start jobs of the redeploy; the lab goes ``stopping``."""
    add_jobs(operation, start_jobs(lab, destroy_first=True))
    operation.options[forwards.PUBLISHED_OPTION] = forwards.published_ids(lab)
    operation.options.pop(Operation.MORE_JOBS_OPTION, None)
    fields = ["options", "updated_at"]
    if operation.status == Operation.Status.WAITING_USER:
        operation.status = Operation.Status.RUNNING
        fields.append("status")
    operation.save(update_fields=fields)
    lab.transition_to(Lab.State.STOPPING, reason=f"redeploy, operation {operation.pk}")
    operation.append_log([f"Stop and start jobs of {lab.name} created.", configs_log(lab)])


def _still_applyable(operation: Operation, lab: Lab) -> bool:
    """True when the lab can still be redeployed; else the operation is cancelled."""
    if lab.state in APPLYABLE:
        return True
    state = lab.get_state_display().lower()
    operation.append_log([f"{lab.name} is {state}: redeploy dropped, nothing stopped."])
    operation.finish(Operation.Status.CANCELLED, f"{lab.name} became {state}.")
    return False


def after_extraction(operation: Operation) -> None:
    """Go on after ``config.save`` (its result handler): wait for the user if a node failed."""
    lab = operation.lab
    _lock(lab)
    if not operation.is_active or not _still_applyable(operation, lab):
        return
    failed = operation.options.get(FAILED_OPTION) or {}
    if failed:
        operation.status = Operation.Status.WAITING_USER
        operation.save(update_fields=["status", "updated_at"])
        operation.append_log(
            [
                f"Warning: no configuration from {', '.join(sorted(failed))}. Nothing is"
                " stopped until the user goes on without it or cancels."
            ]
        )
        return
    _continue(operation, lab)


def _waiting(lab: Lab) -> Operation:
    """Return the operation of ``lab`` waiting for the user after an extraction, locked.

    An Apply now, a stop or a pause (``ASKS_ON_FAILURE``); refuse otherwise.
    """
    current = active_operation(lab)
    if (
        current is None
        or current.kind not in ASKS_ON_FAILURE
        or current.status != Operation.Status.WAITING_USER
    ):
        raise LabActionRefused(f"No operation of {lab.name} waits for an answer.")
    return Operation.objects.select_for_update().get(pk=current.pk)


def go_on_without_configs(lab: Lab, user) -> Operation:
    """Go on with the waiting operation without the configurations that failed.

    An Apply now goes on with its destroy and start, a stop or a pause with its stop job
    (the user chose Stop anyway).
    """
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        operation = _waiting(lab)
        failed = sorted(operation.options.get(FAILED_OPTION) or {})
        who = user.get_username() if user is not None else "NetStudio"
        operation.append_log([f"{who} goes on without the configurations of {', '.join(failed)}."])
        what = f"{operation.get_kind_display()}, lab {lab.name}"
        events.record("lab.operation_continued", what, user=user)
        if operation.kind != Operation.Kind.LAB_REDEPLOY:
            go_on_stop(operation, lab)
        elif _still_applyable(operation, lab):
            _continue(operation, lab)
    logger.info("Lab %s: operation %s goes on", lab.pk, operation.pk)
    return operation


def cancel_after_extraction(lab: Lab, user) -> Operation:
    """Cancel the waiting operation: nothing is stopped, the lab keeps running."""
    _check_write(lab, user)
    with transaction.atomic():
        _lock(lab)
        operation = _waiting(lab)
        who = user.get_username() if user is not None else "NetStudio"
        operation.append_log([f"Cancelled by {who}: nothing was stopped."])
        operation.finish(Operation.Status.CANCELLED, "Cancelled after the extraction.")
        what = f"{operation.get_kind_display()}, lab {lab.name}"
        events.record("lab.operation_cancelled", what, user=user)
    logger.info("Lab %s: operation %s cancelled", lab.pk, operation.pk)
    return operation


def continue_redeploy(operation_id: int) -> Operation | None:
    """Pull the image updates of a redeploy, then create its destroy and start jobs.

    Called by the Celery task ``check_image_updates``. Nothing happens when the operation is
    over (a force stop cancelled it) or already has its destroy and start jobs.
    """
    from apps.operations.services.updates import apply_start_updates

    operation = Operation.objects.select_related("lab", "user").filter(pk=operation_id).first()
    if operation is None or operation.lab is None:
        logger.warning("Redeploy operation %s not found", operation_id)
        return None
    if operation.is_active and operation.options.get(Operation.MORE_JOBS_OPTION):
        apply_start_updates(operation)
    with transaction.atomic():
        operation = Operation.objects.select_for_update().get(pk=operation_id)
        lab = operation.lab
        _lock(lab)
        if not operation.is_active or not operation.options.get(Operation.MORE_JOBS_OPTION):
            logger.info("Redeploy operation %s: nothing to continue", operation_id)
            return operation
        if _still_applyable(operation, lab):
            _add_rest(operation, lab)
    return operation


def destroyed(operation: Operation, lab: Lab) -> None:
    """The destroy of a redeploy succeeded: the lab is ``stopped``, then ``deploying``."""
    lab.refresh_from_db(fields=["state"])
    if lab.state != Lab.State.STOPPING:
        return
    reason = f"redeploy, operation {operation.pk}"
    lab.transition_to(Lab.State.STOPPED, reason=reason)
    lab.transition_to(Lab.State.DEPLOYING, reason=reason)
    lab.last_started_at = timezone.now()
    lab.started_by = operation.user
    lab.save(update_fields=["last_started_at", "started_by", "updated_at"])
    operation.append_log([f"Lab {lab.name} stopped, starting it again."])
