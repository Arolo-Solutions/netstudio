"""The routes snippet of Caddy, rebuilt from the database.

``collect_routes`` reads the deployed web forwards of the running labs; ``sync_gateway`` renders
the snippet (``routes.render_caddy``), writes it into ``GATEWAY_CONFIG_DIR`` atomically (a
temporary file renamed over the old one), only when the content changes, then asks Caddy to
load its configuration again through the admin API (``GATEWAY_CADDY_ADMIN``): Caddy does not
watch the file. A configuration Caddy refuses is rolled back: the previous snippet
is written again, the error kept in ``GatewayState.last_error``, the running routes untouched.
A snippet that cannot be read or written (rights, disk full) fails the same way.
"""

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.gateway.models import GatewayState
from apps.gateway.routes import (
    Route,
    build_route,
    clean_domain,
    gateway_host,
    is_dns_name,
    render_caddy,
)
from apps.labs.models import Lab, PortForward

logger = logging.getLogger(__name__)

#: Lab states whose web apps are reachable: a paused lab's containers do not answer.
ROUTED_STATES = (Lab.State.RUNNING, Lab.State.DEGRADED)
#: Forward statuses whose host port is open: a removal waits for the next redeploy.
ROUTED_STATUSES = (PortForward.Status.DEPLOYED, PortForward.Status.PENDING_REMOVE)
#: Name of the snippet the main Caddyfile imports (``import /etc/caddy/gateway/*.caddy``).
CONFIG_NAME = "routes.caddy"
#: The file is read by the caddy user of its image.
CONFIG_MODE = 0o644
#: Seconds the admin API may take to load the configuration (0.9 s for 1000 routes); the
#: sync holds the state row lock meanwhile.
RELOAD_TIMEOUT = 10


class ReloadError(Exception):
    """Caddy did not load its configuration: unreachable, or the configuration was refused."""


@dataclass(frozen=True)
class SyncResult:
    """What a sync did: ``off``, ``unchanged``, ``written`` or ``failed`` (Caddy refused)."""

    state: str
    routes: int = 0
    generation: int = 0


#: Web values that give a route.
WEB_VALUES = (PortForward.Web.HTTP, PortForward.Web.HTTPS)


def web_rules():
    """Return the TCP web forwards, with their lab, host and node, in naming order."""
    return (
        PortForward.objects.filter(protocol=PortForward.Protocol.TCP, web__in=WEB_VALUES)
        .select_related("lab__host", "node")
        .order_by("lab_id", "node_id", "node_port")
    )


def assign_hosts(rules: list[PortForward], domain: str) -> dict[int, str | None]:
    """Return the gateway name of each rule (by pk), None when every name it may take is taken.

    A node with several web forwards: the lowest node port keeps ``<node>-<lab>``, the others
    are named ``<node>-<port>-<lab>``. Short names are given first, for every node, so a new
    second web port of one node never takes the short name another node already has. Names can
    still meet (nodes ``R1`` and ``r1``, node ``web`` with port 8443 next to node
    ``web-8443``): the later rule then takes ``<node>-<port>-<lab>``, and a rule whose name is
    still taken gets none, so Caddy never sees two sites with the same name. ``rules``
    come in ``web_rules()`` order.
    """
    firsts: dict[int, int] = {}
    for rule in rules:
        firsts.setdefault(rule.node_id, rule.pk)
    ordered = sorted(rules, key=lambda rule: firsts[rule.node_id] != rule.pk)
    taken: set[str] = set()
    hosts: dict[int, str | None] = {}
    for rule in ordered:
        first = firsts[rule.node_id] == rule.pk
        hosts[rule.pk] = None
        for name_port in (None, rule.node_port) if first else (rule.node_port,):
            host = gateway_host(rule.node.name, rule.lab_id, domain, name_port)
            if host not in taken:
                taken.add(host)
                hosts[rule.pk] = host
                break
    return hosts


def collect_routes(domain: str) -> list[Route]:
    """Return a route per deployed (or pending removal) web forward of a running or degraded
    lab, named by ``assign_hosts``; a rule without a name is logged and left out."""
    rules = list(web_rules().filter(status__in=ROUTED_STATUSES, lab__state__in=ROUTED_STATES))
    hosts = assign_hosts(rules, domain)
    routes = []
    for rule in rules:
        host = hosts[rule.pk]
        if host is None:
            logger.warning(
                "Gateway: no route for forward %s of lab %s, its names are taken",
                rule.pk,
                rule.lab_id,
            )
            continue
        try:
            route = build_route(
                node_name=rule.node.name,
                lab_id=rule.lab_id,
                web=rule.web,
                host_address=rule.lab.host.shown_address,
                host_port=rule.host_port,
                domain=domain,
            )
        except ValueError as error:
            # A value that cannot go into the Caddyfile: this route only is left out.
            logger.warning("Gateway: no route for forward %s: %s", rule.pk, error)
            continue
        routes.append(Route(host, route.target, route.tls_skip_verify))
    return routes


def _write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary file renamed over it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text)
    temporary.chmod(CONFIG_MODE)
    os.replace(temporary, path)


def reload_caddy() -> None:
    """Ask Caddy to load the main Caddyfile again (it imports the snippet from its own disk).

    Nothing when ``GATEWAY_CADDY_ADMIN`` is empty (a dev clone without Caddy). Raises
    ``ReloadError`` with the reason when the Caddyfile cannot be read, Caddy is unreachable or it
    refuses the configuration.
    """
    admin = settings.GATEWAY_CADDY_ADMIN.strip()
    if not admin:
        return
    try:
        caddyfile = Path(settings.GATEWAY_CADDYFILE).read_bytes()
    except OSError as error:
        raise ReloadError(
            f"Main Caddyfile not readable ({settings.GATEWAY_CADDYFILE}): {error}"
        ) from error
    try:
        response = httpx.post(
            f"{admin.rstrip('/')}/load",
            content=caddyfile,
            headers={"Content-Type": "text/caddyfile"},
            timeout=RELOAD_TIMEOUT,
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        raise ReloadError(f"Caddy not reached: {error}") from error
    if response.status_code != 200:
        raise ReloadError(
            f"Caddy refused the routes ({response.status_code}): {response.text[:500]}"
        )


def _digest(text: str) -> str:
    """Return the SHA-256 of what Caddy loads: the snippet ``text`` and the main Caddyfile it
    is posted with, so a new Caddyfile alone (an upgrade) is loaded at the next sync too. An
    unreadable Caddyfile counts as empty: the reload then says why it failed."""
    try:
        caddyfile = Path(settings.GATEWAY_CADDYFILE).read_bytes()
    except OSError:
        caddyfile = b""
    digest = hashlib.sha256(text.encode())
    digest.update(b"\0")
    digest.update(caddyfile)
    return digest.hexdigest()


def _apply(path: Path, text: str, previous: str | None) -> None:
    """Write ``text`` and have Caddy load it; on any error put ``previous`` back and raise
    ``ReloadError``. A snippet Caddy did not accept never stays on disk: the next restart of
    Caddy would load it. A rollback that fails is logged and keeps the first error."""
    try:
        _write(path, text)
    except OSError as error:
        raise ReloadError(f"Routes snippet not written ({path}): {error}") from error
    try:
        reload_caddy()
    except Exception as error:
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                _write(path, previous)
        except OSError as undo:
            logger.error("Gateway: previous routes snippet not put back (%s): %s", path, undo)
        if isinstance(error, ReloadError):
            raise
        raise ReloadError(f"Reload failed: {error}") from error


def _failed(state: GatewayState, routes: int, error: Exception) -> SyncResult:
    """Keep ``error`` in the state, log it and return the ``failed`` result."""
    state.last_error = str(error)
    state.save(update_fields=["last_error", "updated_at"])
    logger.error("Gateway routes not loaded, previous ones kept: %s", error)
    return SyncResult("failed", routes, state.generation)


def sync_gateway() -> SyncResult:
    """Rewrite the routes snippet from the database when it changed, have Caddy load it; return
    what was done.

    "Unchanged" means Caddy already accepted this exact text with this main Caddyfile
    (``GatewayState.loaded_digest``), not only that the file holds it: a write whose reload was
    lost is loaded again, and so is a new Caddyfile (the beat sync runs every 10 minutes). The state
    row (created by migration ``gateway 0002``) is locked for the whole sync, so two workers never
    interleave. A reload refused, Caddy unreachable or a snippet not written: the previous
    snippet comes back,
    ``failed`` with the error kept; the task tries again. The gateway turned off
    (``GATEWAY_DOMAIN`` emptied) empties the routes Caddy serves.
    """
    domain = clean_domain(settings.GATEWAY_DOMAIN)
    path = Path(settings.GATEWAY_CONFIG_DIR) / CONFIG_NAME
    if domain and not is_dns_name(domain):
        logger.error("GATEWAY_DOMAIN %r is not a DNS name: the gateway stays off", domain)
        domain = ""
    # Created by migration; made again if a flush or a restore removed it.
    GatewayState.objects.get_or_create(pk=1)
    loads = bool(settings.GATEWAY_CADDY_ADMIN.strip())
    with transaction.atomic():
        state = GatewayState.objects.select_for_update().get(pk=1)
        routes = collect_routes(domain) if domain else []
        text = render_caddy(routes)
        hosts = sorted(route.host for route in routes)
        try:
            previous = path.read_text() if path.exists() else None
        except OSError as error:
            return _failed(
                state, len(routes), ReloadError(f"Routes snippet not readable ({path}): {error}")
            )
        if not domain and previous is None:
            return SyncResult("off")
        done = state.loaded_digest == _digest(text) if loads else previous == text
        if done and previous == text:
            if state.hosts != hosts or state.last_error:  # state made again, error solved
                state.hosts = hosts
                state.last_error = ""
                state.save(update_fields=["hosts", "last_error", "updated_at"])
            return SyncResult("unchanged" if domain else "off", len(routes), state.generation)
        try:
            _apply(path, text, previous)
        except ReloadError as error:
            return _failed(state, len(routes), error)
        state.generation += 1
        state.written_at = timezone.now()
        state.hosts = hosts
        state.last_error = ""
        state.loaded_digest = _digest(text) if loads else ""
        state.save()
    logger.info(
        "Gateway routes loaded: generation %s, %s routes, %s", state.generation, len(routes), path
    )
    return SyncResult("written" if domain else "off", len(routes), state.generation)
