"""The web terminal relay of the daemon (``tests/contract/terminals.json``).

Both calls carry every terminal session of the host, so the host holds one long-poll whatever
the number of terminals. Their calls count in their own rate limit
(``DAEMON_RATE_LIMIT_TERMINAL``).
"""

from django.http import HttpRequest, HttpResponse, JsonResponse

from apps.daemonapi.services import ratelimit
from apps.daemonapi.views.base import DaemonView, error
from apps.terminals.payloads import read_output, read_poll
from apps.terminals.services.captures import PcapRefused, store_pcap
from apps.terminals.services.relay import daemon_output, daemon_poll


class TerminalPollView(DaemonView):
    """``POST /terminals/poll``: input, size and close of the sessions the daemon runs."""

    rate_scope = ratelimit.TERMINAL_HOST

    def post(self, request: HttpRequest) -> HttpResponse:
        """Answer at once when a session has news, else after ``wait`` seconds."""
        wait, items = read_poll(self.read_json())
        return JsonResponse(daemon_poll(self.host, items, wait))


class TerminalOutputView(DaemonView):
    """``POST /terminals/output``: the output and state of the sessions."""

    rate_scope = ratelimit.TERMINAL_HOST

    def post(self, request: HttpRequest) -> HttpResponse:
        """Store the output; answer the last chunk stored and the close of each session."""
        return JsonResponse(daemon_output(self.host, read_output(self.read_json())))


class CapturePcapView(DaemonView):
    """``PUT /terminals/<id>/pcap``: the pcap of a capture at its end,
    raw body with its ``Content-Length``; read as a stream, bounded by ``CAPTURE_MAX_MB``."""

    def put(self, request: HttpRequest, session_id: int) -> HttpResponse:
        """Keep the pcap; 404 for a session of another host, 409 too late or another pcap
        already sent, 413 too big. The same pcap sent again (its answer was lost) is a 200
        with ``already``."""
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        try:
            session, already = store_pcap(self.host, session_id, request, length)
        except PcapRefused as exc:
            return error(exc.status, "pcap_refused", str(exc))
        return JsonResponse({"id": session.pk, "size": session.pcap_size, "already": already})
