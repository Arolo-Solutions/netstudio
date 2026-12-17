"""What NetStudio shows of the gateway for the forwards of a lab.

One entry per TCP web forward: its address ``https://<name>`` and the state of its route,
computed with the naming of the sync (``sync.assign_hosts``) and the names of the last file
written (``GatewayState.hosts``). Nothing when the gateway is off.
"""

from dataclasses import dataclass

from django.conf import settings
from django.db.models import Q

from apps.gateway.models import GatewayState
from apps.gateway.services.sync import (
    ROUTED_STATES,
    ROUTED_STATUSES,
    WEB_VALUES,
    assign_hosts,
    web_rules,
)
from apps.labs.models import Lab, PortForward

#: In the last file written: the address answers.
PUBLISHED = "published"
#: Will be in the next file, written a few seconds after a change.
PENDING = "pending"
#: Caddy refused the last routes (``GatewayState.last_error``): this one is not served yet.
REFUSED = "refused"
#: The lab is not running or degraded: the address answers once it runs.
LAB_NOT_RUNNING = "lab_not_running"
#: A rule added on a deployed lab: its host port opens at the next start or Apply now.
AFTER_REDEPLOY = "after_redeploy"
#: Every name the rule may take is used by another forward of the lab: no route.
NAME_TAKEN = "name_taken"


@dataclass(frozen=True)
class ForwardGateway:
    """The gateway address of a forward (None when its name is taken) and its state."""

    url: str | None
    state: str


def gateway_error() -> str:
    """Return why the last routes were not loaded (``GatewayState.last_error``), "" once they
    are. Shown to the administrators on the Settings page."""
    return GatewayState.objects.filter(pk=1).values_list("last_error", flat=True).first() or ""


def address_if_web(rule: PortForward) -> str:
    """Return the gateway address ``rule`` gets once web, "" when its name is taken or the
    gateway is off (the naming of ``sync.assign_hosts``, the rule counted as web)."""
    domain = settings.GATEWAY_DOMAIN
    if not domain or rule.protocol != PortForward.Protocol.TCP:
        return ""
    if rule.web != PortForward.Web.NONE:  # already web: the address of the Access tab
        shown = lab_gateways(rule.lab).get(rule.pk)
        return (shown.url or "") if shown else ""
    rules = list(
        PortForward.objects.filter(lab_id=rule.lab_id, protocol=PortForward.Protocol.TCP)
        .filter(Q(web__in=WEB_VALUES) | Q(pk=rule.pk))
        .exclude(Q(status=PortForward.Status.PENDING_REMOVE) & ~Q(pk=rule.pk))
        .select_related("node")
        .order_by("lab_id", "node_id", "node_port")
    )
    host = assign_hosts(rules, domain).get(rule.pk)
    return f"https://{host}" if host else ""


def lab_gateways(lab: Lab) -> dict[int, ForwardGateway]:
    """Return ``{forward pk: ForwardGateway}`` for the web forwards of ``lab``."""
    domain = settings.GATEWAY_DOMAIN
    if not domain:
        return {}
    rules = list(web_rules().filter(lab=lab))
    routed = [rule for rule in rules if rule.status in ROUTED_STATUSES]
    hosts = assign_hosts(routed, domain)
    # The names after the redeploy: the rules pending removal are gone by then.
    future = assign_hosts(
        [rule for rule in rules if rule.status != PortForward.Status.PENDING_REMOVE], domain
    )
    row = GatewayState.objects.filter(pk=1).values_list("hosts", "last_error").first()
    published, refused = (set(row[0] or ()), bool(row[1])) if row else (set(), False)
    running = lab.state in ROUTED_STATES
    shown = {}
    for rule in rules:
        if rule.status == PortForward.Status.PENDING_ADD:
            host, state = future[rule.pk], AFTER_REDEPLOY
        else:
            host = hosts[rule.pk]
            state = PUBLISHED if host in published else (REFUSED if refused else PENDING)
            if not running:
                state = LAB_NOT_RUNNING
        if host is None:
            shown[rule.pk] = ForwardGateway(None, NAME_TAKEN)
        else:
            shown[rule.pk] = ForwardGateway(f"https://{host}", state)
    return shown
