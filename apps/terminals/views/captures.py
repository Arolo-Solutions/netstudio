"""Browser endpoints of the packet captures.

``/labs/<lab>/captures/new?node=<id>&interface=<name>`` (write access): GET the dialog with
the filter, POST starts the capture and answers its live dialog (the terminal dialog, read
only). ``/labs/<lab>/captures/<id>.pcap`` (read access): the pcap of a
capture while it is kept.
"""

import logging

from django.conf import settings
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.core.htmx import hx_notify, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.models import Node
from apps.labs.services.access import Access
from apps.terminals.models import TerminalSession
from apps.terminals.services.captures import capture_blocker, open_capture, pcap_filename
from apps.terminals.services.sessions import TerminalRefused
from apps.terminals.views.sessions import session_context

logger = logging.getLogger(__name__)


class CaptureStartView(LabAccessMixin, View):
    """Start a capture on a link end of the lab (write access)."""

    access = Access.WRITE

    def node(self, data) -> Node:
        """Return the node the request names (404 when not of this lab)."""
        node_id = data.get("node", "")
        if not str(node_id).isdigit():
            raise Http404("No node matches the given query.")
        return get_object_or_404(
            Node.objects.select_related("template"), lab=self.lab, pk=int(node_id)
        )

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """The dialog: the end, the filter, the limits. Opened directly: the lab map."""
        if not is_htmx(request):
            return redirect(reverse("labs:detail", args=[self.lab.pk]) + "?tab=map")
        node = self.node(request.GET)
        context = {
            "lab": self.lab,
            "node": node,
            "interface": request.GET.get("interface", "")[:32],
            "blocker": capture_blocker(self.lab, node),
            "capture_minutes": settings.CAPTURE_MAX_MINUTES,
            "capture_mb": settings.CAPTURE_MAX_MB,
            "capture_days": settings.CAPTURE_KEEP_DAYS,
        }
        return vary_on_htmx(render(request, "terminal_session/capture_modal.html", context))

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Start it; answer its live dialog. A refusal is a toast."""
        node = self.node(request.POST)
        try:
            session = open_capture(
                self.lab,
                node,
                request.POST.get("interface", "")[:32],
                request.POST.get("filter", ""),
                request.user,
            )
        except TerminalRefused as exc:
            response = HttpResponse("")
            response["HX-Reswap"] = "none"
            return hx_notify(response, str(exc), "error")
        return vary_on_htmx(
            render(request, "terminal_session/modal.html", session_context(session))
        )


class CaptureDownloadView(LabAccessMixin, View):
    """``GET /labs/<lab>/captures/<id>.pcap``: the pcap, for every user who sees the lab."""

    access = Access.READ

    def get(self, request: HttpRequest, lab_id: int, session_id: int) -> HttpResponse:
        """Answer the pcap as a download; 404 once it is no longer kept."""
        session = get_object_or_404(
            TerminalSession.objects.select_related("lab", "node"),
            lab=self.lab,
            pk=session_id,
            method=TerminalSession.Method.CAPTURE,
        )
        if not session.pcap:
            raise Http404("The pcap of this capture is not kept any more.")
        try:
            pcap = session.pcap.open("rb")
        except FileNotFoundError:
            raise Http404("The pcap of this capture is not kept any more.") from None
        response = FileResponse(
            pcap,
            as_attachment=True,
            filename=pcap_filename(session),
            content_type="application/vnd.tcpdump.pcap",
        )
        logger.info("Capture %s downloaded by user %s", session.pk, request.user.pk)
        return response
