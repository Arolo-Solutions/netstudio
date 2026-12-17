"""Port forwards of the labs: host ports and rule changes.

``allocate_host_port(host, protocol)`` gives the lowest free port of the host range. A port is
taken by any rule of the host for that protocol, whatever its lab and status: a pending rule
keeps its port reserved. ``access_command(forward, address, credentials_hint)`` gives
the ready-to-copy access string of a rule.

``change_forwards(lab, adds, removes, user)`` adds and removes rules from the Access tab and the
map: on a draft or stopped lab they are written as ``deployed`` (published at the next start);
on a deployed lab they become ``pending_add`` / ``pending_remove`` until the next deployment.
``discard_forward`` puts a pending rule back as it is deployed. None of them creates a
job: a rule reaches the containers only through a deployment, a start or Apply now
(``apps.operations.services.redeploy``; its dialog is ``apply_now.apply_now_preview``).

A start (or Apply now) records the rules its ``lab.deploy`` publishes (``published_forwards``):
a change made while it runs waits for the next start, and a published rule keeps its
host port until the containers are gone, even when it was still ``pending_add``.
"""

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.catalog.models import TemplatePortForward, TemplateService
from apps.catalog.services.templates import described_web
from apps.core import events
from apps.hosts.models import Host
from apps.labs.models import Lab, Node, PortForward
from apps.labs.services.addressing import lock_host
from apps.labs.services.moving import moving_to
from apps.labs.signals import forwards_settled

logger = logging.getLogger(__name__)


class NoFreePort(Exception):
    """Every port of the host range is used; the message is shown to the user."""


def allocate_host_port(host: Host, protocol: str, *, busy: Iterable[int] = ()) -> int:
    """Return the lowest port of the range of ``host`` that no rule uses for ``protocol``.

    The ports the last daemon inventory reported in use on the host (``Host.bound_ports``)
    are skipped, so a deploy does not fail on a port taken outside NetStudio.
    ``busy`` lists ports to skip as well: ports the caller already picked in this transaction
    but has not saved yet. Locks the host row (``SELECT ... FOR UPDATE``) until the end of the
    caller's transaction, so two labs cannot get the same port: call it inside
    ``transaction.atomic()`` and save the ``PortForward`` in the same transaction. Raises
    ``NoFreePort`` when the range is full.
    """
    host = lock_host(host)
    taken = set(
        PortForward.objects.filter(host=host, protocol=protocol).values_list("host_port", flat=True)
    )
    taken.update(busy)
    taken.update(host.bound_ports_for(protocol))
    for port in range(host.port_range_start, host.port_range_end + 1):
        if port not in taken:
            logger.debug("Host %s: port %s/%s allocated", host.pk, port, protocol)
            return port
    raise NoFreePort(
        f"Every port of the range {host.port_range} of host {host.name} is used for {protocol}."
    )


class ForwardRefused(Exception):
    """A rule change NetStudio refuses; ``field`` is the form field the message belongs to."""

    def __init__(self, message: str, field: str | None = None) -> None:
        """Keep the message for the user and the field it concerns (None: the whole form)."""
        super().__init__(message)
        self.field = field


def default_web(template_id: int, node_port: int, protocol: str, description: str) -> str:
    """Return the ``web`` of a new forward of a node of template ``template_id`` (issue #4).

    The template forward on the same port and protocol decides, "not a web app" included: the
    gateway has no access check, so a port the template keeps off it stays off. Without one, a
    description that is exactly "HTTP" or "HTTPS" (``catalog.described_web``). UDP is never
    web. Set on creation only: a value changed later on the forward is kept.
    """
    if protocol != PortForward.Protocol.TCP:
        return PortForward.Web.NONE
    inherited = (
        TemplatePortForward.objects.filter(
            template_id=template_id, port=node_port, protocol=protocol
        )
        .values_list("web", flat=True)
        .first()
    )
    if inherited is not None:
        return PortForward.Web(inherited)
    return PortForward.Web(described_web(protocol, description))


@dataclass(frozen=True)
class NewForward:
    """A rule to add: ``host_port`` None means allocated from the host range."""

    node: Node
    node_port: int
    protocol: str = PortForward.Protocol.TCP
    host_port: int | None = None
    description: str = ""
    #: ``http``, ``https`` or ``none``; empty: inherited (``default_web``).
    web: str = ""


@dataclass
class ForwardChange:
    """What ``change_forwards`` did: rules written, rules removed or now pending removal."""

    pending: bool
    added: list[PortForward] = field(default_factory=list)
    removed: list[PortForward] = field(default_factory=list)


#: Key of the ``lab_start`` / ``lab_redeploy`` operation options: the rules its ``lab.deploy``
#: publishes.
PUBLISHED_OPTION = "forwards"


def published_ids(lab: Lab) -> list[int]:
    """Return the ids of the rules the YAML of ``lab`` publishes: every rule but ``pending_remove``.

    Stored in the options of the ``lab_start`` or ``lab_redeploy`` operation, under
    ``PUBLISHED_OPTION``, when its ``lab.deploy`` payload is built.
    """
    rules = lab.port_forwards.exclude(status=PortForward.Status.PENDING_REMOVE)
    return sorted(rules.values_list("pk", flat=True))


def published_forwards(lab: Lab) -> frozenset[int]:
    """Return the ids of the rules the running deployment of ``lab`` publishes (empty if none).

    The deployment is a start (lab ``deploying``) or an Apply now whose destroy and start jobs
    are created (lab ``stopping`` or ``deploying``). Such a rule is on the containers once the
    deployment ends, even when it is ``pending_add`` now: it cannot be deleted or edited before
    then, else its host port would be freed while Docker still publishes it.
    """
    if lab.state not in (Lab.State.DEPLOYING, Lab.State.STOPPING):
        return frozenset()
    from apps.operations.models import Operation

    operation = (
        Operation.objects.filter(
            lab=lab,
            kind__in=[Operation.Kind.LAB_START, Operation.Kind.LAB_REDEPLOY],
            status__in=Operation.ACTIVE_STATUSES,
        )
        .order_by("-id")
        .first()
    )
    if operation is None:
        return frozenset()
    return frozenset(operation.options.get(PUBLISHED_OPTION) or ())


def forwards_pending(lab: Lab) -> bool:
    """True when a rule change waits for the next deployment.

    Every state but draft and stopped: containers may be on the host with the ports they were
    created with (running, degraded, paused, a transition, or a failed lab not stopped yet).
    Same rule as ``save_topology``.
    """
    return not lab.is_editable


#: When a new rule takes effect, by lab state (``FWD_SUB``).
EFFECT_TEXTS = {
    Lab.State.DRAFT: (
        "The lab has never been started: the rule is saved and applies at the first start."
    ),
    Lab.State.STOPPED: "The lab is stopped: the rule is saved and applies at the next start.",
    Lab.State.RUNNING: (
        "The lab is running: the rule is saved as pending. It applies at the next start, or"
        " with Apply now, which restarts every node."
    ),
    Lab.State.PAUSED: (
        "The lab is paused: the rule is saved as pending. Resuming does not apply it: it needs"
        " a start after a stop, or Apply now."
    ),
    Lab.State.DEPLOYING: (
        "The lab is starting: the rule is saved as pending and applies at the next start."
    ),
    Lab.State.FAILED: (
        "The last operation failed: the rule is saved as pending and applies at the next start."
    ),
}
#: Text of the other deployed states (degraded, pausing, resuming, stopping).
DEPLOYED_EFFECT_TEXT = (
    "The lab is deployed: the rule is saved as pending. It applies at the next start, or with"
    " Apply now, which restarts every node."
)


def effect_text(lab: Lab) -> str:
    """Return the sentence that says when a new rule of ``lab`` takes effect."""
    return EFFECT_TEXTS.get(lab.state, DEPLOYED_EFFECT_TEXT)


#: The BGP port: a forward of it reaches an outside router only on a non-standard port.
BGP_PORT = 179


def bgp_warning(node_port: object) -> bool:
    """True when the forward dialog warns about BGP: the node port typed is 179."""
    return str(node_port or "").strip() == str(BGP_PORT)


def rule_name(forward: PortForward) -> str:
    """Return ``spine1:22/tcp -> 20022`` for messages and the activity log."""
    return f"{forward.node.name}:{forward.node_port}/{forward.protocol} → {forward.host_port}"


def change_forwards(
    lab: Lab,
    adds: Sequence[NewForward] = (),
    removes: Sequence[PortForward] = (),
    user=None,
) -> ForwardChange:
    """Add and remove port forward rules of ``lab``. Never creates a job.

    On a draft or stopped lab, a new rule is ``deployed`` (published at the next start) and a
    removed rule is deleted. On a deployed lab, a new rule is ``pending_add``; a removed
    ``deployed`` rule becomes ``pending_remove`` and keeps its host port until the redeploy,
    a removed ``pending_add`` rule is deleted. A host port given by the user must be in the host
    range and free on the host; the message names the lab that uses it. Raises
    ``ForwardRefused`` (nothing written). Bumps ``Lab.topology_version``, so a studio holding an
    older topology cannot overwrite the change (optimistic locking on ``topology_version``). Logs
    the change as a ``forward_change`` operation of the lab activity.
    """

    with transaction.atomic():
        locked = Lab.objects.select_for_update().select_related("host").get(pk=lab.pk)
        target = moving_to(locked)
        if target:
            raise ForwardRefused(
                f"Lab {locked.name} is moving to {target}: wait for the move to end."
            )
        change = ForwardChange(pending=forwards_pending(locked))
        published = published_forwards(locked)
        for given in removes:
            rule = PortForward.objects.select_related("node").filter(pk=given.pk).first()
            if rule is None or rule.lab_id != locked.pk:
                raise ForwardRefused("This rule no longer exists in this lab.")
            if rule.status == PortForward.Status.PENDING_REMOVE:
                continue
            retire_forward(rule, change.pending, published)
            change.removed.append(rule)
        host = lock_host(locked.host)
        picked: dict[str, set[int]] = {}
        for new in adds:
            rule = _add_forward(locked, host, new, change.pending, picked)
            change.added.append(rule)
        if not (change.added or change.removed):
            return change
        Lab.objects.filter(pk=locked.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
        _record(locked, user, _change_lines(change))
    lab.refresh_from_db(fields=["topology_version", "updated_at"])
    return change


def retire_forward(
    rule: PortForward, pending: bool, published: frozenset[int] = frozenset()
) -> None:
    """Remove ``rule``: ``pending_remove`` when it is deployed on a deployed lab, else deleted.

    A ``pending_add`` rule the running start publishes (``published``) counts as deployed. A
    ``pending_remove`` rule stays as it is. ``pending`` is ``forwards_pending(lab)``. Used by
    ``change_forwards`` and by ``save_topology`` for the rules the studio left out.
    """
    if pending and is_on_containers(rule, published):
        rule.status = PortForward.Status.PENDING_REMOVE
        rule.save(update_fields=["status", "updated_at"])
    elif not pending or rule.status == PortForward.Status.PENDING_ADD:
        rule.delete()


def is_on_containers(rule: PortForward, published: frozenset[int]) -> bool:
    """True when ``rule`` is deployed, or ``pending_add`` and published by the running start."""
    if rule.status == PortForward.Status.DEPLOYED:
        return True
    return rule.status == PortForward.Status.PENDING_ADD and rule.pk in published


def new_forward_status(pending: bool) -> str:
    """Return the status of a new rule: ``pending_add`` on a deployed lab, else ``deployed``."""
    return PortForward.Status.PENDING_ADD if pending else PortForward.Status.DEPLOYED


def _add_forward(
    lab: Lab, host: Host, new: NewForward, pending: bool, picked: dict[str, set[int]]
) -> PortForward:
    """Check and save one new rule of ``lab``; ``picked`` holds the ports taken in this call."""
    node = new.node
    if node.lab_id != lab.pk:
        raise ForwardRefused("This node belongs to another lab.", "node")
    if not node.mgmt_on:
        raise ForwardRefused(
            f"{node.name} is not on the management network: forwards reach a node on its"
            " management interface.",
            "node",
        )
    same = lab.port_forwards.filter(
        node=node, node_port=new.node_port, protocol=new.protocol
    ).exclude(status=PortForward.Status.PENDING_REMOVE)
    existing = same.first()
    if existing is not None:
        raise ForwardRefused(
            f"{node.name} already forwards {new.node_port}/{new.protocol}"
            f" on host port {existing.host_port}.",
            "node_port",
        )
    busy = picked.setdefault(new.protocol, set())
    if new.host_port is None:
        try:
            port = allocate_host_port(host, new.protocol, busy=busy)
        except NoFreePort as error:
            raise ForwardRefused(str(error), "host_port") from error
    else:
        port = new.host_port
        _check_host_port(lab, host, port, new.protocol, busy)
    busy.add(port)
    rule = PortForward(
        lab=lab,
        node=node,
        node_port=new.node_port,
        protocol=new.protocol,
        host_port=port,
        description=new.description,
        web=new.web or default_web(node.template_id, new.node_port, new.protocol, new.description),
        status=new_forward_status(pending),
    )
    rule.save()
    logger.info("Lab %s: port forward %s added (%s)", lab.pk, rule_name(rule), rule.status)
    return rule


def _check_host_port(lab: Lab, host: Host, port: int, protocol: str, busy: set[int]) -> None:
    """Refuse a host port chosen by the user outside the range or already used."""
    if not host.port_range_start <= port <= host.port_range_end:
        raise ForwardRefused(
            f"Pick a port in the range {host.port_range} of {host.name}.", "host_port"
        )
    if port in busy:
        raise ForwardRefused(f"Port {port}/{protocol} is already picked above.", "host_port")
    other = (
        PortForward.objects.filter(host=host, host_port=port, protocol=protocol)
        .select_related("lab", "node")
        .first()
    )
    if other is None:
        return
    if other.lab_id == lab.pk:
        raise ForwardRefused(
            f"Port {port}/{protocol} is already used by {other.node.name}:{other.node_port}"
            " in this lab.",
            "host_port",
        )
    raise ForwardRefused(
        f"Port {port}/{protocol} is already used by lab {other.lab.name} on {host.name}.",
        "host_port",
    )


def discard_forward(rule: PortForward, user=None) -> str:
    """Put a pending rule back as it is deployed, with no restart.

    A ``pending_add`` rule is deleted (its host port is freed), a ``pending_remove`` rule is
    ``deployed`` again. A ``pending_add`` rule the running start publishes becomes
    ``pending_remove``: it keeps its host port until the next start. Returns the status the rule
    had. Raises ``ForwardRefused`` when the rule is not pending.
    """
    with transaction.atomic():
        locked = Lab.objects.select_for_update().get(pk=rule.lab_id)
        rule = PortForward.objects.select_related("node").get(pk=rule.pk)
        status = rule.status
        if status == PortForward.Status.DEPLOYED:
            raise ForwardRefused(f"Rule {rule_name(rule)} has no pending change.")
        _discard(rule, published_forwards(locked))
        Lab.objects.filter(pk=locked.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
        _record(locked, user, [f"Pending change discarded: {rule_name(rule)}"])
    return status


def settle_stopped(lab: Lab) -> tuple[int, int]:
    """Settle the pending rules of ``lab``, now destroyed: return ``(added, removed)``.

    Pending states exist only on a deployed lab: once its containers are gone, a
    ``pending_remove`` rule is deleted and a ``pending_add`` one is ``deployed`` (the next
    start publishes it). Called by the destroy of a stop and by a force stop.
    """
    rules = lab.port_forwards.all()
    removed, _ = rules.filter(status=PortForward.Status.PENDING_REMOVE).delete()
    added = rules.filter(status=PortForward.Status.PENDING_ADD).update(
        status=PortForward.Status.DEPLOYED, updated_at=timezone.now()
    )
    if added or removed:
        Lab.objects.filter(pk=lab.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
        logger.info("Lab %s: pending forwards settled (+%s -%s)", lab.pk, added, removed)
        forwards_settled.send(sender=Lab, lab=lab)
    return added, removed


def discard_all(lab: Lab, user=None) -> int:
    """Discard every pending rule change of ``lab``; return how many there were."""
    with transaction.atomic():
        locked = Lab.objects.select_for_update().get(pk=lab.pk)
        rules = list(
            locked.port_forwards.exclude(status=PortForward.Status.DEPLOYED)
            .select_related("node")
            .order_by("node__name", "node_port", "protocol")
        )
        if not rules:
            return 0
        published = published_forwards(locked)
        for rule in rules:
            _discard(rule, published)
        Lab.objects.filter(pk=locked.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
        _record(locked, user, [f"Pending change discarded: {rule_name(rule)}" for rule in rules])
    return len(rules)


def _discard(rule: PortForward, published: frozenset[int]) -> None:
    """Delete a ``pending_add`` rule, or set a ``pending_remove`` one back to ``deployed``.

    A ``pending_add`` rule in ``published`` becomes ``pending_remove`` instead (see
    ``published_forwards``).
    """
    if rule.status == PortForward.Status.PENDING_ADD and rule.pk in published:
        rule.status = PortForward.Status.PENDING_REMOVE
        rule.save(update_fields=["status", "updated_at"])
    elif rule.status == PortForward.Status.PENDING_ADD:
        rule.delete()
    else:
        rule.status = PortForward.Status.DEPLOYED
        rule.save(update_fields=["status", "updated_at"])
    logger.info("Lab %s: pending change of %s discarded", rule.lab_id, rule_name(rule))


def _change_lines(change: ForwardChange) -> list[str]:
    """Return one activity line per rule added or removed."""
    lines = []
    for rule in change.added:
        lines.append(
            f"Port forward added: {rule_name(rule)}" + (" (pending)" if change.pending else "")
        )
    for rule in change.removed:
        pending = rule.status == PortForward.Status.PENDING_REMOVE
        lines.append(f"Port forward removed: {rule_name(rule)}" + (" (pending)" if pending else ""))
    return lines


#: What each activity line of a port forward change counts as, by its start.
_LINE_KINDS = (
    ("Port forward added", "added"),
    ("Port forward removed", "removed"),
    ("Pending change discarded", "discarded"),
)


def _summary(lines: list[str]) -> str:
    """Return the activity title of several changes: ``Port forwards: 2 added, 1 removed``."""
    counts = [
        f"{sum(line.startswith(start) for line in lines)} {word}"
        for start, word in _LINE_KINDS
        if any(line.startswith(start) for line in lines)
    ]
    return f"Port forwards: {', '.join(counts)}" if counts else f"{len(lines)} port forward changes"


def set_forward_web(rule: PortForward, web: str, user=None) -> PortForward:
    """Change whether ``rule`` is a web app of the lab gateway (issue #4).

    Applies at once, in any lab state: nothing changes on the containers, the gateway follows
    after the commit (``gateway.signals``). Like every rule change, under the lab row lock, refused
    while the lab moves, and it bumps ``Lab.topology_version``: a studio holding an older topology
    cannot write the old value back. Raises ``ForwardRefused`` for an unknown value or
    a UDP rule made web.
    """

    if web not in PortForward.Web.values:
        raise ForwardRefused("Choose none, http or https.", "web")
    with transaction.atomic():
        locked = Lab.objects.select_for_update().get(pk=rule.lab_id)
        target = moving_to(locked)
        if target:
            raise ForwardRefused(
                f"Lab {locked.name} is moving to {target}: wait for the move to end."
            )
        rule = PortForward.objects.select_related("node", "lab").get(pk=rule.pk)
        # Checked on the rule read under the lock: a save may have changed its protocol.
        if web != PortForward.Web.NONE and rule.protocol != PortForward.Protocol.TCP:
            raise ForwardRefused("A UDP port is never a web app.", "web")
        if rule.web == web:
            return rule
        rule.web = web
        rule.save(update_fields=["web", "updated_at"])
        Lab.objects.filter(pk=locked.pk).update(
            topology_version=F("topology_version") + 1, updated_at=timezone.now()
        )
        label = PortForward.Web(web).label
        _record(locked, user, [f"Web app of {rule_name(rule)}: {label}"])
    logger.info("Lab %s: forward %s web set to %s", rule.lab_id, rule.pk, web)
    return rule


def _record(lab: Lab, user, lines: list[str]) -> None:
    """Log a finished ``forward_change`` operation in the activity of ``lab``.

    Written as ``succeeded`` at once: it runs nothing on the host, and so does not count as the
    one running operation of the lab (a rule can change while a start runs).
    """
    from apps.operations.models import Operation

    now = timezone.now()
    summary = lines[0] if len(lines) == 1 else _summary(lines)
    events.record_lines("lab.forwards_changed", f"Lab {lab.name}", lines, user=user)
    Operation.objects.create(
        kind=Operation.Kind.FORWARD_CHANGE,
        lab=lab,
        host=lab.host,
        user=user if user is not None and user.is_authenticated else None,
        status=Operation.Status.SUCCEEDED,
        started_at=now,
        finished_at=now,
        summary=summary[:500],
        log="".join(f"{line}\n" for line in lines),
    )


#: The management service a node port is, when its template names none.
USUAL_SERVICES = {22: "ssh", 830: "netconf", 57400: "gnmi", 443: "https", 80: "http"}


def access_command(
    forward: PortForward, address: str, credentials_hint: str = "", service: str = ""
) -> str:
    """Return the ready-to-copy access string of ``forward`` on the host ``address``.

    A command for the usual services (SSH, NETCONF, HTTPS, HTTP, gNMI), with the login of the
    template credentials hint (``"admin / NokiaSrl1!"``); without a hint the command names no
    login, so the user's own applies (``ssh lab-host-1 -p 20022``).
    ``service``: the management service of the template on that port (``forward_service``,
    gNMI on 6030 for cEOS); empty, the usual port says it. ``<address>:<host port>`` otherwise,
    and for every UDP rule.
    """
    port = forward.host_port
    login, _, password = (part.strip() for part in credentials_hint.partition("/"))
    target = f"{login}@{address}" if login else address
    if forward.protocol != PortForward.Protocol.TCP:
        return f"{address}:{port}"
    match service or USUAL_SERVICES.get(forward.node_port, ""):
        case "ssh":
            return f"ssh {target} -p {port}"
        case "netconf":
            return f"ssh {target} -p {port} -s netconf"
        case "https" | "restconf" | "api":
            return f"https://{address}:{port}"
        case "http":
            return f"http://{address}:{port}"
        case "gnmi":
            user = f" -u {login}" if login else ""
            secret = f" -p {password}" if password else ""
            return f"gnmic -a {address}:{port}{user}{secret} --skip-verify capabilities"
    return f"{address}:{port}"


def forward_service(forward: PortForward) -> str:
    """Return the management service of the template on the port of ``forward``, or ``""``.

    Reads ``node.template.services.all()``: a caller listing many rules prefetches
    ``node__template__services``.
    """
    template = forward.node.template
    if template.pk is None:
        return ""
    for item in template.services.all():
        if (item.port, item.protocol) == (forward.node_port, forward.protocol):
            return item.service
    return ""


#: Name of a service on the pages: the management services of the templates, and the web ones.
SERVICE_LABELS = {**dict(TemplateService.Service.choices), "https": "HTTPS", "http": "HTTP"}


def forward_label(forward: PortForward) -> str:
    """Return what ``forward`` is for, as the pages name it.

    Its description; else the management service of the template on its port (``gNMI``, also
    on 6030 for cEOS), else the usual service of a TCP port (``SSH`` for 22), else ``Port 8080``.
    Reads the template services as ``forward_service`` does.
    """
    if forward.description:
        return forward.description
    service = forward_service(forward)
    if not service and forward.protocol == PortForward.Protocol.TCP:
        service = USUAL_SERVICES.get(forward.node_port, "")
    return SERVICE_LABELS.get(service) or f"Port {forward.node_port}"


def rule_access(forward: PortForward, address: str) -> str:
    """Return ``access_command`` for ``forward`` with the login of its node."""
    return access_command(
        forward, address, forward.node.login_hint, service=forward_service(forward)
    )
