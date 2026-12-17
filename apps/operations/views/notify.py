"""``GET /activity/ended/``: the end-of-operation toast polled by the shell.

Every signed-in user, any role: each one is told about the operations they asked for, and about
an Apply now started on a lab shared with them (``services.notify``). The answer has no body;
the toast travels in ``HX-Trigger``.
"""

import re
from urllib.parse import urlsplit

from django.http import HttpRequest, HttpResponse
from django.views import View

from apps.core.htmx import hx_notify, vary_on_htmx
from apps.core.mixins import LoginRequiredMixin
from apps.operations.services import notify

#: Path of a lab page, whose own poll notifies the operations of the lab (``/labs/<id>/``).
LAB_PAGE = re.compile(r"^/labs/(\d+)/\Z")


def open_lab_id(request: HttpRequest) -> int | None:
    """Return the id of the lab whose page sent the poll (``HX-Current-URL``), or None."""
    match = LAB_PAGE.match(urlsplit(request.headers.get("HX-Current-URL", "")).path)
    return int(match.group(1)) if match else None


class EndedOperationsView(LoginRequiredMixin, View):
    """Tell the user which of their long operations ended since the last poll, and which
    redeploys of labs shared with them started."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Answer 204, with a ``notify`` toast when something ended."""
        lab_id = open_lab_id(request)
        ended = notify.ended_operations(request.session, request.user, lab_id)
        started = notify.started_redeploys(request.session, request.user, lab_id)
        response = HttpResponse(status=204)
        toast = notify.notification(ended, started)
        if toast is not None:
            message, status = toast
            hx_notify(response, message, status, sticky=True)
        return vary_on_htmx(response)
