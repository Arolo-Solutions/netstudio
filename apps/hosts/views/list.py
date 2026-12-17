"""Host list."""

from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views import View

from apps.core.htmx import vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.core.tables import Column, Table
from apps.hosts.models import Host
from apps.hosts.services import (
    can_add_host,
    deployed_lab_total,
    host_counts,
    with_lab_counts,
)

#: Columns of the host list: status and containerlab version filters in the headers.
HOST_COLUMNS = (
    Column("name", "Host", sort="name"),
    Column("status", "Status", sort="status", filter="status", all_label="All statuses"),
    Column("daemon", "Daemon", sort="daemon_version"),
    Column("clab", "containerlab", sort="clab_version", filter="clab", all_label="All versions"),
    Column("labs", "Labs", sort="n_deployed_labs", css="p2-num"),
    Column("resources", "Resources"),
    Column("seen", "Last seen", sort="last_seen_at"),
    Column("actions"),
)


def host_table(request: HttpRequest) -> Table:
    """The host table: its state read from the query, the choices of its filters."""
    table = Table(request, id="hosts-table", columns=HOST_COLUMNS, default_sort="name")
    table.set_choices("status", Host.Status.choices)
    versions = (
        Host.objects.exclude(clab_version="")
        .order_by("-clab_version")
        .values_list("clab_version", flat=True)
        .distinct()
    )
    table.set_choices("clab", [(version, version) for version in versions])
    return table


def _filtered(table: Table) -> QuerySet[Host]:
    """Return the hosts matching the search and the column filters of ``table``, in its order.

    The lab count annotation groups the rows, and Django drops ``Meta.ordering`` from
    grouped queries: the table sets the order.
    """
    hosts = with_lab_counts(Host.objects.all())
    if table.search:
        q = table.search
        hosts = hosts.filter(
            Q(name__icontains=q) | Q(address__icontains=q) | Q(description__icontains=q)
        )
    if status := table.value("status"):
        hosts = hosts.filter(status=status)
    if clab := table.value("clab"):
        hosts = hosts.filter(clab_version=clab)
    return table.order(hosts)


class HostListView(RoleRequiredMixin, View):
    """The hosts of NetStudio with their status, versions and resources (administrators)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page, or only the table for htmx (search, filters, sort, pager)."""
        table = host_table(request)
        hosts = table.paginate(_filtered(table))
        context = {"hosts": hosts, "table": table, "filters": table.filters}
        if table.is_swap(request):
            response = render(request, "host/partials/table.html", context)
            return vary_on_htmx(table.respond(request, response))
        context.update(
            counts=host_counts(),
            deployed_labs=deployed_lab_total(),
            can_add_host=can_add_host(),
        )
        return vary_on_htmx(render(request, "host/list.html", context))
