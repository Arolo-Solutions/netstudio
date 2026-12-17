"""Saving a topology from the studio payload.

``save_topology`` replaces the nodes, links, volumes, forwards, lab settings and layout of a
lab in one transaction:

- Optimistic locking: ``expected_version`` must equal ``Lab.topology_version`` (read under a
  row lock), so the second of two people editing the same version gets ``TopologyConflict``.
  A payload never saved before (``None``) matches only a lab never saved (version 0).
- The topology changes only while the lab is ``draft`` or ``stopped``; on a deployed lab only
  the port forwards may differ, and they become pending.
- Rows keep their ids: nodes, links, forwards and volumes are matched by id. A volume keeps its
  ``docker_name`` (so its data) when its name, path or node change; a volume missing from the
  payload, or whose node is deleted, goes to ``remove_pending`` with ``node = NULL``. The
  studio has already asked the user to confirm. The save queues their removal on the
  host (``apps.operations.services.volumes.queue_volume_removal``).
- An automatic management address is kept from the last allocation unless a fixed
  address now takes it; the allocation itself is ``labs.services.addressing``.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from django.db import transaction
from django.db.models import CharField, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone

from apps.catalog.models import Template
from apps.core import events
from apps.hosts.models import Host
from apps.labs.models import Lab, Link, Node, NodeVolume, PortForward
from apps.labs.services import forwards
from apps.labs.services.moving import moving_to
from apps.labs.services.topology.changes import save_summary, topology_changes
from apps.labs.services.topology.options import write_node_files, write_node_options
from apps.labs.services.topology.payload import (
    ElementId,
    ForwardSpec,
    NodeSpec,
    Topology,
    is_client_id,
    lab_payload,
    parse_payload,
    target,
)
from apps.labs.services.topology.stacks import member_stages, write_stacks
from apps.labs.services.topology.validation import Issue, ValidationResult, validate

logger = logging.getLogger(__name__)


class TopologyError(Exception):
    """The topology was not saved."""


class TopologyConflict(TopologyError):
    """Someone saved the topology since ``expected_version`` was read (two people editing)."""

    def __init__(self, expected: int | None, current: int) -> None:
        """Keep both versions, for the message shown to the user."""
        super().__init__(
            f"The topology was saved by someone else (version {current}, you edited {expected})."
            " Reload the studio."
        )
        self.expected = expected
        self.current = current


class TopologyReadOnly(TopologyError):
    """The lab is deployed: only its port forwards can change."""


class TopologyInvalid(TopologyError):
    """The payload has blocking errors: nothing was written."""

    def __init__(self, result: ValidationResult) -> None:
        """Keep the validation result, for the studio; the message is its blocking errors."""
        super().__init__(" ".join(_sentence(issue.message) for issue in result.blocking))
        self.result = result


def _sentence(message: str) -> str:
    """Return ``message`` ending with a period, so that the messages join as sentences."""
    message = message.strip()
    return message if message.endswith((".", "?", "!")) else f"{message}."


@dataclass(frozen=True)
class SaveResult:
    """The new version, the row id of each client id and the validation result."""

    topology_version: int
    ids: dict[str, int]
    validation: ValidationResult


def save_topology(
    lab: Lab,
    payload: dict | Topology,
    user,
    expected_version: int | None,
    *,
    copies: dict | None = None,
):
    """Save ``payload`` as the topology of ``lab`` and return a ``SaveResult``.

    Raises ``PayloadError`` (wrong shape), ``TopologyConflict``, ``TopologyReadOnly`` or
    ``TopologyInvalid``; in every case nothing is written. ``copies`` (Duplicate only) maps the
    client id of a new stack instance to the instance it copies: it takes that snapshot.
    """
    topology = payload if isinstance(payload, Topology) else parse_payload(payload)
    with transaction.atomic():
        result, changes = _save(
            lab,
            topology,
            user,
            expected_version,
            copies=copies,
        )
        _record(lab, user, result.topology_version, changes)
    logger.info("Lab %s: topology version %s saved by %s", lab.pk, result.topology_version, user)
    return result


def rehearse_save[T](lab: Lab, topology: Topology, user, render: Callable[[Lab], T]) -> T:
    """Return ``render(lab)`` with ``topology`` saved as ``save_topology`` would, writing nothing.

    The save runs in a transaction that is rolled back once ``render`` has read the rows, so
    what ``render`` sees is exactly what a save would store (host ports allocated, volumes
    kept or created), against the stored version whatever ``expected_version`` the payload
    carries. Used by the YAML preview of the studio. Raises ``TopologyReadOnly`` or
    ``TopologyInvalid`` like the save.

    The removal of the volumes that left the topology is not queued and not logged: that
    operation would never exist (the rendered file does not depend on it).
    """
    with transaction.atomic():
        rehearsal = Lab.objects.get(pk=lab.pk)
        _save(rehearsal, topology, user, rehearsal.topology_version, rehearsal=True)
        rendered = render(rehearsal)
        transaction.set_rollback(True)
    return rendered


def _save(
    lab: Lab,
    topology: Topology,
    user,
    expected_version: int | None,
    *,
    rehearsal: bool = False,
    copies: dict | None = None,
) -> tuple[SaveResult, list[str]]:
    """Write ``topology``; return the result and one line per change (``save_topology``).

    ``rehearsal`` (``rehearse_save``): the writes are rolled back, so the volume removal on the
    host is neither queued nor logged.
    """
    with transaction.atomic():
        locked = Lab.objects.select_for_update().select_related("host").get(pk=lab.pk)
        if (expected_version or 0) != locked.topology_version:
            raise TopologyConflict(expected_version, locked.topology_version)
        target = moving_to(locked)
        if target:
            raise TopologyReadOnly(
                f"Lab {locked.name} is moving to {target}: wait for the move to end."
            )
        deployed = not locked.is_editable
        before = parse_payload(lab_payload(locked))
        if deployed and _without_forwards(topology) != _without_forwards(before):
            raise TopologyReadOnly(
                f"Lab {locked.name} is {locked.state}: stop it to change its topology;"
                " only port forwards can change now."
            )
        result = validate(locked, topology, user, copies)
        if result.blocking:
            raise TopologyInvalid(result)
        # The host row lock serialises the host port choice of every lab of the host.
        Host.objects.select_for_update().get(pk=locked.host_id)
        removing = frozenset(
            locked.port_forwards.filter(status=PortForward.Status.PENDING_REMOVE).values_list(
                "pk", flat=True
            )
        )
        changes = topology_changes(before, topology, deployed, removing)
        writer = _Writer(locked, topology, rehearsal=rehearsal, copies=copies)
        if not deployed:
            writer.write_topology()
        writer.write_forwards(deployed)
        if not deployed and not rehearsal:
            _queue_volume_removal(locked, user)
        version = locked.topology_version + 1
        Lab.objects.filter(pk=locked.pk).update(
            topology_version=version,
            mgmt_outbound=topology.mgmt_outbound,
            update_images_at_start=topology.update_images_at_start,
            layout=topology.layout,
            updated_at=timezone.now(),
        )
    lab.topology_version = version
    lab.mgmt_outbound = topology.mgmt_outbound
    lab.update_images_at_start = topology.update_images_at_start
    lab.layout = topology.layout
    return SaveResult(version, writer.ids, result), changes


def _record(lab: Lab, user, version: int, changes: list[str]) -> None:
    """Log the save as a finished ``topology_save`` operation of the lab activity.

    Written as ``succeeded`` at once, as a port forward change (``forwards._record``): it runs
    nothing on the host, so it is not the one running operation of the lab. The operations app
    is imported here, not at the top: it imports this package.
    """
    from apps.operations.models import Operation

    for code, words in (("login", "Login "), ("forwards", "Port forward ")):
        told = [line for line in changes if line.startswith(words)]
        if told:
            events.record_lines(f"lab.{code}_changed", f"Lab {lab.name}", told, user=user)
    now = timezone.now()
    lines = [f"Topology version {version} saved.", *changes]
    Operation.objects.create(
        kind=Operation.Kind.TOPOLOGY_SAVE,
        lab=lab,
        host=lab.host,
        user=user if user is not None and user.is_authenticated else None,
        status=Operation.Status.SUCCEEDED,
        started_at=now,
        finished_at=now,
        summary=save_summary(changes)[:500],
        log="".join(f"{line}\n" for line in lines),
    )


def _queue_volume_removal(lab: Lab, user) -> None:
    """Queue the removal on the host of the volumes that left the topology.

    The operations app creates the ``volume_remove`` operation (imported here, not at the top:
    it imports this package).
    """
    from apps.operations.services.volumes import queue_volume_removal

    queue_volume_removal(lab, user)


def _without_forwards(topology: Topology) -> tuple:
    """Return what a deployed lab cannot change: everything but the forwards.

    "Update images at start" is not part of the topology: it can change any time. The
    management address of an automatic node is left out (the payload ignores it).
    """
    nodes = sorted(
        (replace(node, forwards=(), mgmt_ipv4=node.fixed_ipv4) for node in topology.nodes),
        key=lambda node: str(node.id),
    )
    links = sorted(topology.links, key=lambda link: str(link.id))
    stacks = sorted(topology.stacks, key=lambda stack: str(stack.id))
    return (topology.mgmt_outbound, topology.layout, nodes, links, stacks)


class _Writer:
    """Writes one validated topology; ``ids`` maps each client id to its new row id."""

    def __init__(
        self, lab: Lab, topology: Topology, *, rehearsal: bool = False, copies=None
    ) -> None:
        """Start from the stored rows of ``lab``; a ``rehearsal`` logs nothing."""
        self.lab = lab
        self.topology = topology
        self.rehearsal = rehearsal
        self.ids: dict[str, int] = {}
        self.node_pk: dict[ElementId, int] = {}
        self.stack_pk: dict[ElementId, int] = {}
        self.copies = copies or {}
        self.new_stacks: dict = {}
        self.now = timezone.now()

    def remember(self, element_id: ElementId, pk: int) -> None:
        """Record the row id of a client id."""
        if is_client_id(element_id):
            self.ids[element_id] = pk

    def write_topology(self) -> None:
        """Nodes, then volumes and links, then the deletion of the nodes left out."""
        stored = {node.pk: node for node in self.lab.nodes.all()}
        self.remove_volumes()
        self.free_unique_values()
        # Instances left out go with their members (CASCADE): none of them is in the payload.
        self.stack_pk, self.new_stacks = write_stacks(
            self.lab, self.topology, self.remember, self.copies
        )
        self.write_nodes(stored)
        self.write_volumes()
        write_node_files(self.topology, self.node_pk, self.remember)
        self.write_links()
        removed = set(stored) - set(self.node_pk.values())
        # Forwards and configurations of a deleted node go with it (CASCADE).
        Node.objects.filter(pk__in=removed).delete()

    def free_unique_values(self) -> None:
        """Give the stored rows temporary unique values, so that two rows can swap names.

        Node names, management addresses, link interfaces and volume names and paths are
        unique; each row gets its final value back in the writes that follow.
        """
        text_id = Cast("id", CharField())
        self.lab.nodes.update(name=Concat(Value("~"), text_id), mgmt_ipv4=None)
        self.lab.links.update(
            a_interface=Concat(Value("~a"), text_id), b_interface=Concat(Value("~b"), text_id)
        )
        self.lab.volumes.filter(node__isnull=False).update(
            name=Concat(Value("~"), text_id), path=Concat(Value("/~"), text_id)
        )

    def write_nodes(self, stored: dict[int, Node]) -> None:
        """Create or update each node of the payload."""
        templates = {
            template.slug: template
            for template in Template.objects.filter(
                slug__in={node.template for node in self.topology.nodes}
            )
        }
        fixed = {node.fixed_ipv4 for node in self.topology.nodes if node.fixed_ipv4}
        for spec in self.topology.nodes:
            node = stored.get(spec.id) if not is_client_id(spec.id) else None
            kept_ipv4 = node.mgmt_ipv4 if node else None
            node = node or Node(lab=self.lab)
            template = templates[spec.template]
            node.name = spec.name
            node.template = template
            node.image_reference = spec.image_reference
            node.label = spec.label
            node.icon = spec.icon
            node.cpu = spec.cpu
            node.memory_mb = spec.memory_mb
            node.env = spec.env
            node.exec = list(spec.exec)
            write_node_options(node, spec)
            node.startup_choice = spec.startup_choice
            node.startup_version_id = spec.startup_version
            node.mgmt_on = spec.mgmt_on or not template.is_app
            node.mgmt_mode = spec.mgmt_mode
            node.mgmt_ipv4 = self.mgmt_ipv4(spec, node.mgmt_on, kept_ipv4, fixed)
            node.x = spec.x
            node.y = spec.y
            node.stack_id = self.stack_pk.get(spec.stack) if spec.stack is not None else None
            node.stack_member = spec.stack_member if node.stack_id else ""
            if node.stack_id in self.new_stacks and spec.stack not in self.copies:
                # A member of a new drop waits for its wait_for members, from the snapshot;
                # a copy of a lab keeps the stages of the members it copies.
                node.stages = member_stages(self.new_stacks[node.stack_id], node.stack_member)
            node.save()
            self.node_pk[spec.id] = node.pk
            self.remember(spec.id, node.pk)

    @staticmethod
    def mgmt_ipv4(spec: NodeSpec, mgmt_on: bool, kept: str | None, fixed: set) -> str | None:
        """The fixed address; for an automatic one, the last allocation unless now fixed."""
        if not mgmt_on:
            return None
        if spec.mgmt_mode == Node.MgmtMode.FIXED:
            return spec.mgmt_ipv4
        return kept if kept not in fixed else None

    def remove_volumes(self) -> None:
        """Set ``remove_pending`` on the stored volumes left out of the payload.

        Done first, so they keep their name and path: ``node = NULL`` takes them out of the
        uniqueness of names and paths on the node.
        """
        wanted = {
            volume.id
            for node in self.topology.nodes
            for volume in node.volumes
            if not is_client_id(volume.id)
        }
        removed = list(
            self.lab.volumes.filter(node__isnull=False)
            .exclude(status=NodeVolume.Status.REMOVE_PENDING)
            .exclude(pk__in=wanted)
            .values_list("pk", flat=True)
        )
        if removed:
            # The data is deleted on the host by a volumes.remove job.
            NodeVolume.objects.filter(pk__in=removed).update(
                node=None, status=NodeVolume.Status.REMOVE_PENDING, updated_at=self.now
            )
            if not self.rehearsal:
                logger.info("Lab %s: volumes %s to remove from the host", self.lab.pk, removed)

    def write_volumes(self) -> None:
        """Create or update each volume of the payload, matched by id (its data is kept)."""
        stored = {
            volume.pk: volume
            for volume in self.lab.volumes.filter(node__isnull=False).exclude(
                status=NodeVolume.Status.REMOVE_PENDING
            )
        }
        for spec in self.topology.nodes:
            for volume_spec in spec.volumes:
                volume = None if is_client_id(volume_spec.id) else stored.get(volume_spec.id)
                volume = volume or NodeVolume(lab=self.lab)
                volume.node_id = self.node_pk[spec.id]
                volume.name = volume_spec.name
                volume.path = volume_spec.path
                volume.save()
                self.remember(volume_spec.id, volume.pk)

    def write_links(self) -> None:
        """Match links by id; a stored link left out is deleted."""
        stored = {link.pk: link for link in self.lab.links.all()}
        kept = set()
        for spec in self.topology.links:
            link = None if is_client_id(spec.id) else stored.get(spec.id)
            link = link or Link(lab=self.lab)
            link.a_node_id = self.node_pk[spec.a_node]
            link.a_interface = spec.a_interface
            link.b_node_id = self.node_pk[spec.b_node]
            link.b_interface = spec.b_interface
            link.label = spec.label
            link.mtu = spec.mtu
            link.save()
            kept.add(link.pk)
            self.remember(spec.id, link.pk)
        Link.objects.filter(lab=self.lab).exclude(pk__in=kept).delete()

    def write_forwards(self, deployed: bool) -> None:
        """Write the port forwards: as ``deployed`` on a stopped or draft lab, pending else.

        On a deployed lab a new rule is ``pending_add``; a ``deployed`` rule left
        out becomes ``pending_remove`` (it keeps its port until the redeploy) and a
        ``pending_add`` one left out is deleted. A ``pending_remove`` rule is never written
        back, even when the payload still carries it. A deployed rule cannot be edited: it is
        removed and added again. A ``pending_add`` rule the running start publishes counts as
        deployed (``forwards.published_forwards``).
        """
        published = forwards.published_forwards(self.lab)
        node_pk = self.node_pk or {node.id: node.id for node in self.topology.nodes}
        stored = {rule.pk: rule for rule in self.lab.port_forwards.all()}
        # A rule pending removal never comes back from a payload: it stays pending
        # on a deployed lab, and is deleted on a stopped one (its containers are gone).
        removing = {
            pk for pk, rule in stored.items() if rule.status == PortForward.Status.PENDING_REMOVE
        }
        wanted = [
            (node_pk[node.id], forward)
            for node in self.topology.nodes
            for forward in node.forwards
            if is_client_id(forward.id) or forward.id not in removing
        ]
        kept = {forward.id for _node, forward in wanted if not is_client_id(forward.id)}
        for pk, rule in stored.items():
            if pk not in kept:
                forwards.retire_forward(rule, deployed, published)
        taken = set(
            PortForward.objects.filter(host_id=self.lab.host_id).values_list(
                "host_port", "protocol"
            )
        ) | {(forward.host_port, forward.protocol) for _node, forward in wanted}
        templates = dict(Node.objects.filter(lab=self.lab).values_list("pk", "template_id"))
        for node_id, forward in wanted:
            rule = None if is_client_id(forward.id) else stored.get(forward.id)
            if rule is not None and deployed and forwards.is_on_containers(rule, published):
                self.check_unchanged(rule, node_id, forward)
                rule.description = forward.description
                # The web app applies at once (issue #4): nothing changes on the containers.
                rule.web = forward.web or rule.web
                rule.save(update_fields=["description", "web", "updated_at"])
                continue
            kept_port = rule.host_port if rule and rule.protocol == forward.protocol else None
            moved = rule is not None and (rule.node_id, rule.node_port, rule.protocol) != (
                node_id,
                forward.node_port,
                forward.protocol,
            )
            rule = rule or PortForward(lab=self.lab)
            rule.node_id = node_id
            rule.node_port = forward.node_port
            rule.protocol = forward.protocol
            rule.description = forward.description
            # A web sent unchanged with a rule moved to another port is the old port's: the new
            # port inherits again (``chosen`` empty).
            chosen = "" if moved and forward.web == rule.web else forward.web
            if chosen:
                rule.web = chosen
            elif rule.pk is None or moved:
                # Inherited when the rule is new or points at another port (issue #4); a web
                # set by hand on an unchanged rule is kept.
                rule.web = forwards.default_web(
                    templates[node_id], forward.node_port, forward.protocol, forward.description
                )
            port = forward.host_port or kept_port
            rule.host_port = port or self.allocate_host_port(forward, node_id, taken)
            taken.add((rule.host_port, rule.protocol))
            rule.status = forwards.new_forward_status(deployed)
            rule.save()
            self.remember(forward.id, rule.pk)

    def check_unchanged(self, rule: PortForward, node_id: int, forward: ForwardSpec) -> None:
        """Refuse an edit of a deployed rule (other than its description) on a deployed lab."""
        same = (rule.node_id, rule.node_port, rule.protocol) == (
            node_id,
            forward.node_port,
            forward.protocol,
        ) and forward.host_port in (None, rule.host_port)
        if not same:
            raise TopologyInvalid(
                ValidationResult(
                    errors=[
                        Issue(
                            target("node", node_id),
                            "forwards",
                            "forward_deployed",
                            f"Rule {rule} is deployed: remove it and add a new one.",
                            True,
                        )
                    ]
                )
            )

    def allocate_host_port(self, forward: ForwardSpec, node_id: int, taken: set) -> int:
        """Return the lowest free port of the host range for ``forward.protocol``.

        ``forwards.allocate_host_port`` reads the stored rules of the host; ``taken`` adds the
        ports of this payload not saved yet. A full range is a blocking error.
        """
        busy = {port for port, protocol in taken if protocol == forward.protocol}
        try:
            return forwards.allocate_host_port(self.lab.host, forward.protocol, busy=busy)
        except forwards.NoFreePort as error:
            raise TopologyInvalid(
                ValidationResult(
                    errors=[
                        Issue(
                            target("node", node_id),
                            "forwards",
                            "no_free_host_port",
                            str(error),
                            True,
                        )
                    ]
                )
            ) from error
