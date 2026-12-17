"""Host lifecycle: register, edit, maintenance, revoke the daemon, delete."""

import ipaddress
import logging

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, ProtectedError, Q, QuerySet
from django.utils import timezone

from apps.core import events
from apps.core.errors import Conflict
from apps.hosts.models import Host
from apps.hosts.services.tokens import issue_enrollment_token
from apps.labs.models import Lab, PortForward

logger = logging.getLogger(__name__)

#: Key of the PostgreSQL advisory lock held while a host is counted and added.
_ADD_HOST_LOCK = 0x4E53_484F


def can_add_host() -> bool:
    """Return whether the edition allows one more host."""
    limit = settings.EDITION.max_hosts
    return limit is None or Host.objects.count() < limit


def host_limit_error() -> Conflict:
    """Return the refusal of a host over the limit of the edition (409 ``edition_limit``)."""
    limit = settings.EDITION.max_hosts
    return Conflict(
        f"NetStudio {settings.EDITION.name} manages {limit} lab host{'' if limit == 1 else 's'}"
        " at most.",
        code="edition_limit",
    )


def _check_host_limit() -> None:
    """Refuse one more host than the edition allows (409 ``edition_limit``).

    The lock lasts until the end of the transaction, so two requests never both take the last
    place.
    """
    if settings.EDITION.max_hosts is None:
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_ADD_HOST_LOCK])
    if not can_add_host():
        raise host_limit_error()


def create_host(host: Host) -> str:
    """Save a new ``host`` (``pending``) with its first enrollment token.

    Return the token in clear, to show once in the install command. ``Conflict``
    (``edition_limit``) when the edition allows no more hosts.
    """
    with transaction.atomic():
        _check_host_limit()
        host.save()
        events.record("host.created", f"Host {host.name}")
        token, _ = issue_enrollment_token(host)
    logger.info("Host %s (%s) registered", host.pk, host.name)
    return token


def update_host(host: Host) -> None:
    """Save the edited settings of ``host``; the status may change with the maintenance flag."""
    with transaction.atomic():
        changes = events.saved_changes(host)
        host.save()
        host.refresh_status()
        if changes:
            events.record("host.changed", f"Host {host.name}", changes=changes)
    logger.info("Host %s settings saved", host.pk)


def port_range_error(host: Host, start: int, end: int) -> str:
    """Return why ``start-end`` cannot be the port range of ``host``, or ``""``.

    The range cannot shrink below the host ports of the port forwards of its labs: a port
    stays reserved while its lab is stopped.
    """
    if host.pk is None:
        return ""
    used = sorted(set(PortForward.objects.filter(host=host).values_list("host_port", flat=True)))
    outside = [port for port in used if not start <= port <= end]
    if not outside:
        return ""
    low, high = used[0], used[-1]
    ports = f"Ports {low} to {high} are" if low != high else f"Port {low} is"
    return (
        f"{ports} in use by port forwards of the labs of this host. The range must include "
        f"{'them' if low != high else 'it'}."
    )


def subnet_pool_error(host: Host, pool: str) -> str:
    """Return why ``pool`` cannot be the management pool of ``host``, or ``""``.

    The pool must keep every subnet allocated to a lab of the host: a lab keeps its subnet
    until it is deleted. An invalid ``pool`` is left to the model validation.
    """
    if host.pk is None:
        return ""
    try:
        network = ipaddress.ip_network(pool, strict=True)
    except ValueError:
        return ""
    allocated = []
    # A lab on an external management network has a subnet outside the pool.
    labs = host.labs.exclude(mgmt_subnet="").filter(mgmt_external__isnull=True)
    for value in labs.values_list("mgmt_subnet", flat=True):
        try:
            allocated.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            continue
    allocated.sort(key=lambda subnet: (int(subnet.network_address), subnet.prefixlen))
    outside = [
        subnet
        for subnet in allocated
        if subnet.version != network.version or not subnet.subnet_of(network)
    ]
    if not outside:
        return ""
    kept = f"{allocated[0]} to {allocated[-1]}" if len(allocated) > 1 else str(allocated[0])
    return f"The pool must keep the subnets already allocated to the labs of this host: {kept}."


def set_maintenance(host: Host, on: bool) -> None:
    """Put ``host`` in maintenance or end it."""
    with transaction.atomic():
        host.maintenance = on
        changes = events.saved_changes(host, ["maintenance"])
        host.save(update_fields=["maintenance", "updated_at"])
        host.refresh_status()
        if changes:
            events.record("host.maintenance", f"Host {host.name}", changes=changes)
    logger.info("Host %s maintenance %s", host.pk, "on" if on else "off")


def revoke_daemon(host: Host) -> None:
    """Cut the daemon of ``host`` off at once.

    The credential is revoked (every daemon call then answers 401) and so is the unused
    enrollment token, so that the host needs a new installation with a new token.
    """
    now = timezone.now()
    with transaction.atomic():
        credential = host.active_credential
        if credential is not None:
            credential.revoked_at = now
            credential.save(update_fields=["revoked_at", "updated_at"])
        host.enrollment_tokens.filter(used_at__isnull=True, revoked_at__isnull=True).update(
            revoked_at=now
        )
        host.refresh_status()
        events.record("host.revoked", f"Host {host.name}")
    logger.info("Daemon of host %s revoked", host.pk)


class HostInUse(Exception):
    """The host still has labs assigned: it cannot be deleted."""


def in_use_message(lab_names: list[str]) -> str:
    """Return why a host with ``lab_names`` cannot be deleted."""
    count = len(lab_names)
    labs = f"{count} labs are" if count > 1 else "1 lab is"
    return (
        f"{labs} assigned to this host: {', '.join(lab_names)}. {settings.EDITION.keep_labs_hint}"
    )


def assigned_lab_names(host: Host) -> list[str]:
    """Return the names of the labs assigned to ``host``, sorted."""
    return list(host.labs.order_by("name").values_list("name", flat=True))


def delete_host(host: Host) -> None:
    """Delete ``host``, its tokens, credential and checks.

    Raises ``HostInUse`` while a lab is assigned to it: a lab never changes host, so its labs
    must be deleted first. The host row is locked so that the check and the delete see the
    same labs; the ``PROTECT`` foreign keys of labs and port forwards back it up.
    """
    host_id, name = host.pk, host.name
    with transaction.atomic():
        Host.objects.select_for_update().filter(pk=host_id).first()
        names = assigned_lab_names(host)
        if names:
            raise HostInUse(in_use_message(names))
        try:
            host.delete()
            events.record("host.deleted", f"Host {name}")
        except ProtectedError as error:
            raise HostInUse(in_use_message(assigned_lab_names(host))) from error
    logger.info("Host %s (%s) deleted", host_id, name)


def with_lab_counts(hosts: QuerySet[Host]) -> QuerySet[Host]:
    """Annotate ``n_deployed_labs`` on ``hosts``, read by ``Host.deployed_lab_count``."""
    return hosts.annotate(
        n_deployed_labs=Count("labs", filter=Q(labs__state__in=Lab.DEPLOYED_STATES))
    )


def deployed_lab_total() -> int:
    """Return the number of deployed labs across every host (KPI of the host list)."""
    return Lab.objects.filter(state__in=Lab.DEPLOYED_STATES).count()


def host_counts() -> dict[str, int]:
    """Return the number of hosts per status, for the KPIs of the host list."""
    statuses = Host.Status
    return Host.objects.aggregate(
        online=Count("pk", filter=Q(status=statuses.ONLINE)),
        maintenance=Count("pk", filter=Q(status=statuses.MAINTENANCE)),
        pending=Count("pk", filter=Q(status=statuses.PENDING)),
        offline=Count("pk", filter=Q(status__in=[statuses.OFFLINE, statuses.ERROR])),
    )
