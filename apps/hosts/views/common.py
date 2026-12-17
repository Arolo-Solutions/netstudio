"""Helpers shared by the host views: lookup, the token shown once, the detail context."""

import ipaddress

from django.conf import settings
from django.db.models import Count, Q
from django.http import HttpRequest
from django.shortcuts import get_object_or_404

from apps.catalog.images.services.platform import filter_platform, platform_choices, with_platform
from apps.core.htmx import page_query
from apps.core.tables import Table
from apps.hosts.metrics.services import DEFAULT_RANGE, RANGES, host_usage
from apps.hosts.models import Host
from apps.hosts.services import (
    MIN_DOCKER_VERSION,
    SHOW_CHOICES,
    active_enrollment_token,
    assigned_lab_names,
    ca_cert_path,
    host_image_counts,
    host_image_rows,
    in_use_message,
    install_command,
    loopback_server_host,
    server_endpoint,
    server_scheme,
    uninstall_command,
    update_command,
)
from apps.hosts.services.networks import external_network_rows, undeclared_networks
from apps.hosts.services.unmanaged import unmanaged_rows
from apps.hosts.versions import served_version
from apps.labs.models import Lab, NodeVolume, PortForward
from apps.operations.services import orphan_removal
from apps.operations.services.daemon_upgrade import can_upgrade
from apps.operations.services.prune import last_prune

#: Tabs of a registered host, in display order.
TABS = (
    ("overview", "Overview"),
    ("labs", "Labs"),
    ("ports", "Port forwards"),
    ("subnets", "Subnets"),
    ("images", "Images"),
    ("volumes", "Volumes"),
    ("unmanaged", "Unmanaged"),
    ("checks", "Checks"),
    ("daemon", "Daemon"),
    ("settings", "Settings"),
)
DEFAULT_TAB = "overview"
#: Checks per page of the Checks tab.
CHECKS_PER_PAGE = 50
#: Status filter of the Checks tab: value of ``?status=``, label, ``ok`` of the checks shown.
CHECK_STATUSES = (("", "All", None), ("ok", "OK", True), ("error", "Error", False))
#: Polling of the host page: fast while waiting for the daemon, slow otherwise.
POLL_PENDING = "2s"
POLL_REGISTERED = "15s"
#: Polling of the Checks tab, so that a check asked for with Refresh shows up.
POLL_CHECKS = "5s"
#: The host page warns when the disk of Docker's data is fuller than this.
DISK_WARN_PERCENT = 85


def get_host(pk: int) -> Host:
    """Return the host ``pk`` or raise 404."""
    return get_object_or_404(Host, pk=pk)


def _token_key(host: Host) -> str:
    """Return the session key of the fresh token of ``host``."""
    return f"hosts:token:{host.pk}"


def remember_token(request: HttpRequest, host: Host, token: str) -> None:
    """Keep a fresh token until the next page of ``host`` shows it (once)."""
    request.session[_token_key(host)] = token


def pop_token(request: HttpRequest, host: Host) -> str:
    """Return the fresh token of ``host`` and forget it, or ``""`` when there is none."""
    return request.session.pop(_token_key(host), "")


def poll_key(host: Host) -> str:
    """Return what the host page reloads on when it changes: the status, and the state
    of a daemon update (queued, updating, failed), which does not change the status."""
    return f"{host.status}-{host.daemon_upgrade_state}"


def selected_tab(request: HttpRequest) -> str:
    """Return the tab asked for in ``?tab=``, or the default one."""
    tab = request.GET.get("tab", "")
    return tab if tab in dict(TABS) else DEFAULT_TAB


def detail_context(request: HttpRequest, host: Host, tab: str, **extra) -> dict:
    """Return the context of the host page and its tabs."""
    token = pop_token(request, host)
    pending = host.status == Host.Status.PENDING
    context = {
        "host": host,
        "facts": host.host_facts,
        "pending": pending,
        "tabs": TABS,
        "tab": tab,
        "tab_template": f"host/partials/tab_{tab}.html",
        "fresh_token": token,
        "install_command": install_command(token) if token else "",
        "active_token": active_enrollment_token(host),
        "credential": getattr(host, "daemon_credential", None) if not pending else None,
        "active_credential": host.active_credential,
        "update_command": update_command(),
        "uninstall_command": uninstall_command(),
        "server_endpoint": server_endpoint(),
        "server_scheme": server_scheme(),
        "ca_cert_path": ca_cert_path(),
        "loopback_host": loopback_server_host(),
        "min_docker_version": MIN_DOCKER_VERSION,
        "daemon_min_version": settings.DAEMON_MIN_VERSION,
        "daemon_latest_version": settings.DAEMON_LATEST_VERSION,
        "daemon_served_version": served_version(),
        "upgrade_refused": can_upgrade(host) if not pending else "pending",
        "poll_key": poll_key(host),
        "poll_every": POLL_PENDING if pending else POLL_REGISTERED,
        **tab_counts(host, pending),
        "disk_warning": disk_warning(host),
    }
    if tab == "overview":
        context.update(overview_context(host))
    if tab == "labs":
        context["labs"] = host_labs(host)
    if tab == "ports":
        context["forwards"] = host_forwards(host)
    if tab == "subnets":
        context["subnet_labs"] = subnet_labs(host)
    if tab == "settings":
        names = assigned_lab_names(host)
        context["in_use"] = in_use_message(names) if names else ""
        context["external_networks"] = external_network_rows(host)
        context["undeclared_networks"] = undeclared_networks(host)
    if tab == "checks":
        context.update(checks_tab_context(request, host))
    if tab == "images":
        context.update(image_tab_context(request, host))
    if tab == "unmanaged":
        context["unmanaged_labs"] = unmanaged_rows(host)
    if tab == "volumes":
        context.update(volume_tab_context(host))
    context.update(extra)
    return context


def tab_counts(host: Host, pending: bool) -> dict:
    """The counters of the tabs of the host page: what it shows when it is drawn, and what the
    status poll sends again (``host/partials/tab_counts.html``), so that they follow the inventory
    without a reload. A host whose daemon has not enrolled yet has nothing to count."""
    return {
        "image_counts": host_image_counts(host) if not pending else (0, 0),
        "unmanaged_count": (
            host.unmanaged_labs.filter(grouped_in__isnull=True).count() if not pending else 0
        ),
        "volume_count": volume_count(host) if not pending else 0,
        "lab_count": host.labs.count(),
        "forward_count": host.port_forwards.count() if not pending else 0,
        "check_count": host.checks.count() if not pending else 0,
    }


def disk_warning(host: Host) -> bool:
    """Return True when the disk of the host is fuller than ``DISK_WARN_PERCENT``."""
    disk = host.host_facts.disk
    return disk is not None and disk.percent > DISK_WARN_PERCENT


def checks_tab_context(request: HttpRequest, host: Host) -> dict:
    """Return one page of the checks of ``host``, filtered by ``?status=`` (all, ok, error).

    The tab polls the same page and filter, so a new check shows up without moving the reader.
    """
    wanted = request.GET.get("status", "")
    if wanted not in {value for value, _, _ in CHECK_STATUSES}:
        wanted = ""
    counts = host.checks.aggregate(ok=Count("pk", filter=Q(ok=True)), all=Count("pk"))
    counts["error"] = counts["all"] - counts["ok"]
    checks = host.checks.all()
    ok = next(ok for value, _, ok in CHECK_STATUSES if value == wanted)
    if ok is not None:
        checks = checks.filter(ok=ok)
    # A pager only: the status is the segmented control of the tab.
    table = Table(
        request,
        id="host-checks",
        columns=(),
        page_size=CHECKS_PER_PAGE,
        target="#tab-content",
        swap="innerHTML",
        keep=("tab",),
    )
    return {
        "checks": table.paginate(checks),
        "table": table,
        "poll_url": table.current_url,
        "check_status": wanted,
        "check_statuses": [
            {"value": value, "label": label, "count": counts[value or "all"]}
            for value, label, _ in CHECK_STATUSES
        ],
        "poll_checks": POLL_CHECKS,
    }


def overview_context(host: Host) -> dict:
    """Return the Overview tab: chart ranges, the Disk panel, the use by lab."""
    return {
        "ranges": list(RANGES.values()),
        "default_range": DEFAULT_RANGE,
        "usage": host_usage(host),
        "external_networks": external_network_rows(host),
        "disk_warn_percent": DISK_WARN_PERCENT,
        "last_prune": last_prune(host),
    }


def host_labs(host: Host) -> list[Lab]:
    """Return the labs assigned to ``host`` with their owner and node count."""
    return list(
        host.labs.select_related("owner").annotate(node_count=Count("nodes")).order_by("name")
    )


def host_forwards(host: Host) -> list[PortForward]:
    """Return the port forwards of the labs of ``host``, by host port."""
    return list(
        PortForward.objects.filter(host=host)
        .select_related("lab", "node")
        .order_by("host_port", "protocol")
    )


def subnet_labs(host: Host) -> list[Lab]:
    """Return the labs of ``host`` holding a management subnet, by subnet."""
    labs = list(host.labs.exclude(mgmt_subnet="").select_related("mgmt_external"))
    return sorted(labs, key=lambda lab: _subnet_key(lab.mgmt_subnet))


def _subnet_key(value: str) -> tuple[int, int]:
    """Sort key of a subnet: its network address, then its prefix length."""
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return (0, 0)
    return (int(network.network_address), network.prefixlen)


def image_tab_context(request: HttpRequest, host: Host) -> dict:
    """Return the rows and filters of the Images tab (``?q=`` search, ``?show=`` filter); after a
    push or a removal posted through htmx, the filters of the page the user sees."""
    query = page_query(request)
    search = query.get("q", "").strip()
    show = query.get("show", "")
    if show not in dict(SHOW_CHOICES):
        show = ""
    rows = host_image_rows(host, search, show)
    # Vendor and OS / model of each image; their filters offer what the others leave.
    with_platform([row.image for row in rows])
    vendors, os_models = platform_choices([row.image for row in rows])
    vendor = query.get("vendor", "")
    os_model = query.get("os", "")
    kept = {image.pk for image in filter_platform([row.image for row in rows], vendor, os_model)}
    rows = [row for row in rows if row.image.pk in kept]
    return {
        "image_rows": rows,
        "image_filters": {"q": search, "show": show, "vendor": vendor, "os": os_model},
        "show_choices": SHOW_CHOICES,
        "vendor_choices": vendors,
        "os_choices": os_models,
        "image_filtered": bool(search or show or vendor or os_model),
        "image_transfers": any(row.transfer for row in rows),
    }


def volume_count(host: Host) -> int:
    """Return the number of rows of the Volumes tab: lab volumes and orphans."""
    return NodeVolume.objects.filter(lab__host=host).count() + host.orphan_volumes.count()


def volume_tab_context(host: Host) -> dict:
    """Return the Volumes tab: app volumes of the labs of ``host``, then orphans.

    Each orphan carries ``removing`` when its removal is queued. ``volume_total`` adds the
    sizes known; ``disk_free_gb`` comes from the last facts of the host.
    """
    volumes = list(
        NodeVolume.objects.filter(lab__host=host)
        .select_related("lab", "node")
        .order_by("lab__name", "id")
    )
    orphans = list(host.orphan_volumes.all())
    for orphan in orphans:
        orphan.removing = orphan_removal(host, orphan.name) is not None
    sizes = [item.size_bytes for item in [*volumes, *orphans] if item.size_bytes is not None]
    return {
        "volumes": volumes,
        "orphans": orphans,
        "volume_total": sum(sizes),
        "disk_free_gb": host.host_facts.disk_free_gb,
    }
