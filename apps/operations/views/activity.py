"""Admin Activity page (``/activity/``).

Every operation on labs, hosts and images, with filters, a pager, the full log of each one in
its expanded row, and a CSV export of what the filters select. Administrators only.
"""

import csv
from urllib.parse import urlencode

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.accounts.models import User
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.core.tables import Column, Table
from apps.core.templatetags.ui import local_datetime
from apps.operations.models import Operation
from apps.operations.services import activity
from apps.operations.views.common import PAGE_SIZE, render_operation

#: Columns of the admin activity table (the expanded row spans them).
COLUMNS = 7


#: First characters that make a spreadsheet read a CSV cell as a formula (CSV injection).
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: str) -> str:
    """Return ``value`` safe for a spreadsheet: a quote before a leading formula character.

    Lab names, node names and summaries are typed by users; an administrator opens the export.
    """
    return f"'{value}" if value.startswith(FORMULA_STARTS) else value


def _filters(request: HttpRequest) -> dict[str, str]:
    """Return the filters of the query string, with the default period."""
    return activity.activity_filters(request.GET)


def _query(filters: dict[str, str]) -> str:
    """Return the filters as a query string prefix (``a=1&...&``), for the export link."""
    values = {key: value for key, value in filters.items() if value}
    return f"{urlencode(values)}&" if values else ""


#: Columns of the Activity table: the filters of ``activity.activity`` in the headers,
#: the search in the toolbar. Only the time sorts: the other orders mean little in a log.
ACTIVITY_COLUMNS = (
    Column("chev", css="p2-chev"),
    Column(
        "when",
        "When",
        sort="created_at",
        filter="period",
        default=activity.DEFAULT_PERIOD,
        all_choice=False,
    ),
    Column("operation", "Operation", filter="kind", all_label="All operations"),
    Column("target", "Target", filter="target", all_label="All targets"),
    Column("user", "User", filter="user", all_label="All users"),
    Column("result", "Result", filter="result", all_label="All results"),
    Column("duration", "Duration", css="p2-num"),
)


def activity_table(request: HttpRequest) -> Table:
    """The Activity table: its state read from the query, the choices of its filters."""
    table = Table(
        request,
        id="activity-table",
        columns=ACTIVITY_COLUMNS,
        default_sort="-when",
        page_size=PAGE_SIZE,
    )
    users = (
        User.objects.filter(operations__isnull=False)
        .distinct()
        .order_by("first_name", "last_name", "username")
    )
    table.set_choices("period", activity.PERIODS)
    table.set_choices("kind", Operation.Kind.choices)
    table.set_choices("target", activity.TARGETS)
    table.set_choices(
        "user",
        [("system", "system")]
        + [(person.pk, person.get_full_name() or person.get_username()) for person in users],
    )
    table.set_choices("result", activity.RESULTS)
    return table


class ActivityView(RoleRequiredMixin, View):
    """The Activity page; the toolbar, the column filters, the sort and the pager reload only
    the table for HTMX."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page, or the table fragment for HTMX."""
        filters = _filters(request)
        table = activity_table(request)
        operations = table.paginate(table.order(activity.activity(filters)))
        context = {
            "table": table,
            "filters": filters,
            "operations": operations,
            "export_url": f"{reverse('operations:export')}?{_query(filters).rstrip('&')}",
        }
        if not operations:
            # A fresh install says so, rather than "nothing matches" with no filter set.
            context["any_operation"] = Operation.objects.exists()
        if table.is_swap(request):
            context["oob"] = True
            response = render(request, "operation/partials/table.html", context)
            return vary_on_htmx(table.respond(request, response))
        return vary_on_htmx(render(request, "operation/activity.html", context))


class ActivityExportView(RoleRequiredMixin, View):
    """CSV of the operations the filters select (the Export CSV button)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return ``activity.csv``: when, user, operation, target, status, duration, summary."""
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="activity.csv"'
        writer = csv.writer(response)
        writer.writerow(["When", "User", "Operation", "Target", "Result", "Duration", "Summary"])
        for operation in activity.activity(_filters(request)).iterator(chunk_size=500):
            writer.writerow(
                [
                    local_datetime(operation.created_at),
                    csv_cell(activity.user_label(operation.user)),
                    csv_cell(activity.operation_title(operation)),
                    csv_cell(activity.target(operation)[1]),
                    activity.result_badge(operation)[1],
                    activity.format_duration(activity.duration(operation)),
                    csv_cell(operation.summary),
                ]
            )
        return response


class OperationDetailView(RoleRequiredMixin, View):
    """The expanded row of one operation of the Activity page: its full log."""

    def get(self, request: HttpRequest, operation_id: int) -> HttpResponse:
        """Render the row for HTMX; opened directly, go to the Activity page."""
        if not is_htmx(request):
            return redirect("operations:activity")
        operation = get_object_or_404(Operation, pk=operation_id)
        url = reverse("operations:detail", args=[operation.pk])
        return render_operation(request, operation, url, COLUMNS)
