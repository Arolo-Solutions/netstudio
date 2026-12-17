"""Lab list, the home page (``/``)."""

from dataclasses import replace

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views import View

from apps.core.htmx import vary_on_htmx
from apps.core.mixins import LoginRequiredMixin, user_has_role
from apps.core.tables import Column, Table
from apps.hosts.models import Host
from apps.hosts.services import host_counts
from apps.labs.models import Lab
from apps.labs.services.access import CREATOR_ROLES, is_administrator, writable_lab_ids
from apps.labs.services.labs import (
    LabFilters,
    filter_labs,
    filter_options,
    lab_counts,
    scope_counts,
)
from apps.labs.services.netmap import TRANSITION_STATES
from apps.operations.models import Operation


def deleting_lab_ids(labs) -> set[int]:
    """Return the ids of ``labs`` whose deletion is queued (a ``lab_delete`` in progress).

    Such a lab keeps its state until its host has removed it (an offline host: until its daemon
    is back), and refuses every action: its row says "Deleting" instead.
    """
    return set(
        Operation.objects.filter(
            lab__in=labs, kind=Operation.Kind.LAB_DELETE, status__in=Operation.ACTIVE_STATUSES
        ).values_list("lab_id", flat=True)
    )


#: Columns of the lab list: host, state, owner and tag filters in the headers; the
#: team filter has no column and stays in the toolbar with the search.
LAB_COLUMNS = (
    Column("name", "Lab", sort="name"),
    Column("state", "State", sort=("state_rank", "name"), filter="state", all_label="All states"),
    Column("host", "Host", sort="host__name", filter="host", all_label="All hosts"),
    Column("owner", "Owner", sort="owner__username", filter="owner", all_label="All owners"),
    Column("nodes", "Nodes", sort="node_count", css="p2-num"),
    Column("last_start", "Last start", sort="last_started_at"),
    Column("tags", "Tags", filter="tag", all_label="All tags"),
    Column("actions"),
)


def lab_table(request: HttpRequest, filters: LabFilters, options: dict) -> Table:
    """The lab table: its state read from the query, the choices of its column filters."""
    table = Table(
        request,
        id="labs-table",
        columns=LAB_COLUMNS,
        default_sort="state",
        keep=("scope",),
        filters={"team": filters.team},
    )
    table.set_choices("state", options["states"])
    table.set_choices("host", [(host.pk, host.name) for host in options["hosts"]])
    table.set_choices(
        "owner",
        [(owner.pk, owner.get_full_name() or owner.get_username()) for owner in options["owners"]],
    )
    table.set_choices("tag", [(tag, tag) for tag in options["tags"]])
    return table


class LabListView(LoginRequiredMixin, View):
    """Labs the user owns or that are shared with them or their teams."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page, or only the table for htmx (toolbar, headers, pager, polls)."""
        filters = LabFilters.from_query(request.GET)
        user = request.user
        options = filter_options(user)
        table = lab_table(request, filters, options)
        # A column filter value that is not one of its choices is dropped, as the header says.
        filters = replace(
            filters, host=table.value("host"), owner=table.value("owner"), tag=table.value("tag")
        )
        labs = table.paginate(table.order(filter_labs(user, filters)))
        deleting = deleting_lab_ids(labs)
        context = {
            "table": table,
            "labs": labs,
            "deleting": deleting,
            # A start, stop, pause, resume or deletion is running: the rows reload until it
            # ends (a deleted lab then leaves the list).
            "in_transition": bool(deleting) or any(lab.state in TRANSITION_STATES for lab in labs),
            "writable": writable_lab_ids(user, Lab.objects.filter(pk__in=[lab.pk for lab in labs])),
            "filters": filters,
            "host_links": is_administrator(user),
            "can_create": user_has_role(user, CREATOR_ROLES),
            **options,
        }
        context.update(
            scopes=scope_counts(user),
            counts=lab_counts(user),
            hosts_kpi=host_counts(),
            total_hosts=Host.objects.count(),
        )
        if table.is_swap(request):
            # The table, and out of band the rail, tab and tile counts, which a lab action
            # changes.
            response = render(request, "lab/partials/rows_refresh.html", context)
            return vary_on_htmx(table.respond(request, response))
        return vary_on_htmx(render(request, "lab/list.html", context))
