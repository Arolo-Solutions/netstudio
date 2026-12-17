"""Manage a lab started by hand, once, for the Manage dialog of the Unmanaged tab, the REST API
and the MCP tools: read it on the host, show the proposal, create the NetStudio lab, and with
"Manage and restart" stop the lab started by hand so the new one starts.

``ManageCrud(user)``: the roles that create labs, as the dialog. The steps are those of
``apps.hosts.services.manage``; this class holds the checks of the dialog so that every caller
refuses the same values the same way:

- ``read`` queues the read of the topology on the host (an operation);
- ``proposal`` turns its result into the proposal (409 ``pending`` while the daemon reads,
  ``read_failed`` when it could not);
- ``manage`` creates the lab: the name and the fixed addresses are checked, the subnet shown
  must still be free, and stopping the lab started by hand needs ``confirm_destroy``, the name
  of that lab typed again (the dialog's tick box sends it).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction

from apps.core.allowed import denied_hosts
from apps.core.edition import call
from apps.core.errors import BadRequest, Conflict, Invalid, NotFound
from apps.hosts.models import Host, UnmanagedLab
from apps.hosts.services.manage import (
    ManageRefused,
    Proposal,
    build_proposal,
    check_addresses,
    check_destroyable,
    check_name,
    manage,
    read_operation,
    read_result,
    request_destroy,
    request_read,
)
from apps.labs.models import Lab
from apps.labs.services.access import require_creator
from apps.labs.services.labs import CLOSED_HOST_STATUSES
from apps.labs.services.topology import PayloadError, SaveResult, TopologyError, TopologyInvalid
from apps.operations.models import Operation
from apps.operations.services.labs import LabActionRefused


class ManageInvalid(Invalid):
    """The lab was not created: what the dialog shows again with its errors (422).

    ``values`` are the addresses typed (node: address), ``lab_name`` the name typed; a refusal
    that proposes the addresses again (the subnet was taken meanwhile) has ``values`` None.
    """

    def __init__(
        self, message: str, *, operation: Operation, blocking: list | None = None, **context
    ) -> None:
        """Keep the read and the context of the dialog; ``details`` for the API, with the
        ``blocking`` issues of a read that cannot become a lab."""
        self.operation = operation
        self.context = context
        fields = {}
        if context.get("name_error"):
            fields["name"] = [context["name_error"]]
        if context.get("address_errors"):
            fields["addresses"] = context["address_errors"]
        if context.get("confirm_error"):
            fields["confirm_destroy"] = [message]
        details = {"fields": fields} if fields else None
        errors = [*(blocking or []), *context.get("save_errors", [])]
        if errors:
            details = {**(details or {}), "errors": errors}
        super().__init__(message, details=details)


@dataclass
class Managed:
    """A lab created by Manage, and what came with it."""

    lab: Lab
    saved: SaveResult
    proposal: Proposal
    #: The stop of the lab started by hand ("Manage and restart"), None otherwise.
    destroy: Operation | None = None
    #: Why that stop could not be queued (the host went offline since the check).
    destroy_error: str = ""
    notes: list[str] = field(default_factory=list)


class ManageCrud:
    """What ``user`` may do with the labs started by hand on a host."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def hand_run(self, host_id, name: str) -> UnmanagedLab:
        """Return the lab started by hand ``name`` of a host that heads its group (404)."""
        require_creator(self.user)
        try:
            pk = int(host_id)
        except TypeError, ValueError:
            raise NotFound("No host matches the given id.") from None
        if not Host.objects.filter(pk=pk).exclude(pk__in=denied_hosts(self.user)).exists():
            raise NotFound("No host matches the given id.")
        hand_run = (
            UnmanagedLab.objects.select_related("host", "managed_as")
            .filter(host_id=pk, name=name, grouped_in__isnull=True)
            .first()
        )
        if hand_run is None:
            raise NotFound("No lab started by hand of this host has that name.")
        return hand_run

    @staticmethod
    def blocked(hand_run: UnmanagedLab) -> None:
        """Refuse a lab already managed (409 ``managed``) or a host that takes no lab (409
        ``refused``)."""
        if hand_run.managed_as_id:
            raise Conflict(
                f"{hand_run.name} is already managed as the lab {hand_run.managed_as.name}.",
                code="managed",
            )
        host = hand_run.host
        if host.status in CLOSED_HOST_STATUSES:
            state = host.get_status_display().lower()
            raise Conflict(f"Host {host.name} is {state}: no lab is created there.", code="refused")

    def read(self, host_id, name: str) -> Operation:
        """Queue the read of the lab on its host (a read still running is reused)."""
        hand_run = self.hand_run(host_id, name)
        self.blocked(hand_run)
        return request_read(hand_run, self.user)

    def _read(self, hand_run: UnmanagedLab, operation_id):
        """Return the read ``operation_id`` of the host and the topology it got."""
        operation = read_operation(hand_run.host, operation_id)
        if operation is None:
            raise NotFound("No read of this host matches the given operation id.")
        if operation.is_active:
            raise Conflict("The daemon is still reading the lab: ask again.", code="pending")
        topology, error = read_result(operation)
        if topology is None:
            raise Conflict(error, code="read_failed")
        return operation, topology

    def proposal(self, host_id, name: str, operation_id, mgmt_network=None) -> Proposal:
        """Return the proposal of the read ``operation_id``: nodes, images, addresses, subnet,
        warnings. ``mgmt_network``: ``isolated`` or an external network id of the host;
        default the one the lab uses today, if declared."""
        hand_run = self.hand_run(host_id, name)
        self.blocked(hand_run)
        _, topology = self._read(hand_run, operation_id)
        return build_proposal(hand_run, topology, _choice(mgmt_network), self.user)

    def manage(self, host_id, name: str, data: Mapping) -> Managed:
        """Create the ``draft`` lab from the read ``data["operation"]``, as the dialog posts it:
        ``name``, ``addresses`` (node: address, empty for Automatic), ``mgmt_network``,
        ``subnet`` (the subnet shown with the proposal), ``restart`` and ``confirm_destroy``
        (the name of the lab started by hand, needed with ``restart``). ``ManageInvalid`` when
        the values are refused; the lab is then not created."""
        hand_run = self.hand_run(host_id, name)
        self.blocked(hand_run)
        operation, topology = self._read(hand_run, data.get("operation"))
        proposal = build_proposal(hand_run, topology, _choice(data.get("mgmt_network")), self.user)
        lab_name = _text(data, "name").strip()
        addresses = data.get("addresses") or {}
        if not isinstance(addresses, Mapping) or not all(
            isinstance(value, str) for value in addresses.values()
        ):
            raise BadRequest("addresses must map node names to addresses (empty: Automatic).")
        nodes = {row.name for row in proposal.nodes}
        unknown = sorted(set(addresses) - nodes)
        values = {row.name: str(addresses.get(row.name, "")).strip() for row in proposal.nodes}
        restart = bool(data.get("restart"))
        confirmed = _text(data, "confirm_destroy") == hand_run.name
        name_error = check_name(hand_run.host, lab_name, self.user) if lab_name else ""
        if not lab_name:
            name_error = "Type a lab name."
        address_errors = check_addresses(proposal, values)
        for node in unknown:
            address_errors[node] = "No node of the lab has this name."
        context = {
            "values": values,
            "lab_name": lab_name,
            "name_error": name_error,
            "address_errors": address_errors,
            "confirmed": confirmed,
        }
        shown = _text(data, "subnet")
        if proposal.subnet is not None and str(proposal.subnet) != shown:
            raise ManageInvalid(
                f"The subnet {shown} was given to another lab meanwhile: the addresses are"
                f" proposed again in {proposal.subnet}. Check them, then Manage.",
                operation=operation,
                lab_name=lab_name,
                refused=True,
                confirmed=confirmed,
                values=None,
            )
        if name_error or address_errors or not proposal.can_manage:
            message = "The lab was not created: check the fields."
            blocking = []
            if not proposal.can_manage:
                message = proposal.subnet_error or "The lab cannot be created from this read."
                blocking = [str(notice) for notice in proposal.result.errors]
            raise ManageInvalid(message, operation=operation, blocking=blocking, **context)
        if restart:
            if not confirmed:
                raise ManageInvalid(
                    "Tick the box to confirm that the lab started by hand is stopped, or use"
                    " Manage to only create the lab.",
                    operation=operation,
                    confirm_error=True,
                    refused=True,
                    **context,
                )
            try:
                check_destroyable(hand_run)
            except ManageRefused as exc:
                raise ManageInvalid(
                    str(exc), operation=operation, refused=True, **context
                ) from None
        try:
            lab, saved = manage(proposal, lab_name, values, shown, self.user)
        except ManageRefused as exc:
            raise ManageInvalid(
                str(exc),
                operation=operation,
                lab_name=lab_name,
                refused=True,
                confirmed=confirmed,
                values=None,
            ) from None
        except TopologyInvalid as exc:
            context["save_errors"] = [i.message for i in exc.result.blocking]
            raise ManageInvalid(
                "The topology cannot be saved.", operation=operation, refused=True, **context
            ) from None
        except (PayloadError, TopologyError) as exc:
            context["save_errors"] = [str(exc)]
            raise ManageInvalid(
                "The topology cannot be saved.", operation=operation, refused=True, **context
            ) from None
        managed = Managed(lab=lab, saved=saved, proposal=proposal)
        managed.notes = [notice.title for notice in proposal.result.warnings]
        if count := len(saved.validation.errors):
            managed.notes.append(
                f"{count} topology {'error' if count == 1 else 'errors'} to fix in the studio"
            )
        if restart:
            try:
                # Before the destroy: nothing is stopped for a lab that could not start.
                with transaction.atomic():
                    call(settings.EDITION.start_check, lab, self.user, False)
                managed.destroy = request_destroy(hand_run, lab, proposal.topology_file, self.user)
            except (ManageRefused, LabActionRefused) as exc:
                # The host went offline since the check, or a limit of the edition is reached.
                managed.destroy_error = f"{exc} {lab.name} stays a draft."
        return managed


def _choice(value) -> str | None:
    """Return the management network choice as the dialog posts it (None: the default)."""
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise BadRequest("mgmt_network must be isolated or an external network id.")
    return str(value)


def _text(data: Mapping, key: str) -> str:
    """Return the string ``data[key]`` (empty when missing)."""
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BadRequest(f"{key} must be a string.")
    return value
