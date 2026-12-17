"""Helpers shared by the activity views of the operations app and of the lab page."""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from apps.core.htmx import vary_on_htmx
from apps.operations.models import Operation
from apps.operations.services.activity import log_lines, operation_steps

#: Operations per page of the activity tables.
PAGE_SIZE = 20


def render_operation(
    request: HttpRequest, operation: Operation, detail_url: str, colspan: int
) -> HttpResponse:
    """Render the expanded row of ``operation``, or its log block alone (``?part=log``).

    The log block polls itself every 2 s while the operation runs.
    """
    context = {
        "operation": operation,
        "lines": log_lines(operation.log),
        "steps": operation_steps(operation),
        "detail_url": detail_url,
        "colspan": colspan,
    }
    template = "operation/partials/detail.html"
    if request.GET.get("part") == "log":
        template = "operation/partials/log_block.html"
    return vary_on_htmx(render(request, template, context))
