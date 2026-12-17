"""The Templates page.

Templates grouped by category (Routers, Firewalls, Apps), with a search and vendor and state
filters, then the Stacks, not filtered. Through htmx the toolbar reloads only
the groups (``HX-Target: template-groups``); opened directly, the URL renders the whole page.
"""

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views import View

from apps.catalog.services import stacks, templates
from apps.core.edition import call
from apps.core.htmx import is_htmx, page_query, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin

FILTERS = ("q", "vendor", "state")


def filters_of(request: HttpRequest) -> dict[str, str]:
    """Return the list filters of the request.

    An action posted from the list carries none: its filters are those of the page it was
    posted from (``HX-Current-URL``), so the refreshed groups match the toolbar.
    """
    params = page_query(request)
    return {name: params.get(name, "") for name in FILTERS}


def groups_context(request: HttpRequest) -> dict:
    """Context of the groups: templates by category, filters and their choices."""
    filters = filters_of(request)
    rows = templates.list_templates(
        search=filters["q"], vendor=filters["vendor"], state=filters["state"]
    )
    groups = templates.grouped(rows)
    # Who can use each template, when the edition limits it.
    access = call(settings.EDITION.template_access, list(rows))
    if access is not None:
        for group in groups:
            for row in group["rows"]:
                row["access"] = access.get(row["template"].pk)
    # The Stacks section follows the search and the state filter too.
    stack_rows = stacks.stack_rows(search=filters["q"], state=filters["state"])
    return {
        "stack_rows": stack_rows,
        "groups": groups,
        "has_access": access is not None,
        "filters": filters,
        "is_filtered": any(filters.values()),
        "is_empty": not any(group["rows"] for group in groups),
        "vendors": templates.vendors(),
        "STATE_ENABLED": templates.STATE_ENABLED,
        "STATE_DISABLED": templates.STATE_DISABLED,
    }


class TemplateListView(RoleRequiredMixin, View):
    """The Templates page (administrators)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page, or only the groups for the toolbar."""
        context = groups_context(request)
        if is_htmx(request) and request.headers.get("HX-Target") == "template-groups":
            return vary_on_htmx(render(request, "template/partials/groups.html", context))
        return vary_on_htmx(render(request, "template/list.html", context))
