"""Browser endpoints of the web terminals.

``POST /labs/<lab>/nodes/<node>/terminal`` opens a session (write access on the lab) and
answers the terminal dialog; ``/terminals/<token>/`` is the session, for its user only, with
write access on its lab checked again at every call: ``output`` (long-poll read), ``input``,
``resize`` and ``close`` (JSON, CSRF checked like every POST); ``?resume=1`` on the session
gives its dialog to a reloaded page, or 204 once it is over. JavaScript drives them
(``static/js/terminal.js``): a terminal needs keystrokes and a stream, which HTMX cannot do.
``ended`` is the box shown once the session is over (HTMX partial): why it ended, Reconnect,
or for a capture its packet count and pcap, asking for itself again every 3 s until the pcap
is there (``PCAP_WAIT``).
"""

import json
import logging
import math
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import capfirst
from django.views import View

from apps.core.htmx import hx_notify, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin, LoginRequiredMixin
from apps.daemonapi.services import ratelimit
from apps.labs.models import Node
from apps.labs.services.access import Access, effective_access, satisfies
from apps.terminals.models import TerminalSession
from apps.terminals.services.relay import GONE, read_output, state_badge
from apps.terminals.services.sessions import (
    InputRefused,
    SessionEnded,
    TerminalRefused,
    add_input,
    open_session,
    request_close,
    resize,
    touch_browser,
)

logger = logging.getLogger(__name__)

#: The reason of a session closed by its user.
CLOSED_BY_USER = "closed by the user"

#: How long after the end of a capture its box asks for the pcap, which the daemon sends after
#: the capture stops (a large one takes a while); then it says where the pcap will be listed.
PCAP_WAIT = timedelta(minutes=2)

#: Answer of the last poll of the ended box: htmx swaps it and stops polling.
STOP_POLLING = 286


def _access_tab(lab) -> str:
    """Return the Access tab of ``lab``."""
    return reverse("labs:detail", args=[lab.pk]) + "?tab=access"


def session_context(session: TerminalSession) -> dict:
    """Return what the terminal panel needs: its URLs and what it runs on (for a capture, its
    pcap download and its limits)."""
    token = session.token
    label, badge = state_badge(session.status)
    context = {
        "session": session,
        "node": session.node,
        "lab": session.lab,
        "state": {"label": label, "badge": badge},
        "urls": {
            "ended": reverse("terminals:ended", args=[token]),
            "output": reverse("terminals:output", args=[token]),
            "input": reverse("terminals:input", args=[token]),
            "resize": reverse("terminals:resize", args=[token]),
            "close": reverse("terminals:close", args=[token]),
            "page": reverse("terminals:page", args=[token]),
            "reopen": reverse(
                "terminals:console" if session.is_console else "terminals:open",
                args=[session.lab_id, session.node_id],
            ),
        },
    }
    if session.is_capture:
        context["urls"]["download"] = reverse("terminals:pcap", args=[session.lab_id, session.pk])
        context["capture_minutes"] = settings.CAPTURE_MAX_MINUTES
        context["capture_mb"] = settings.CAPTURE_MAX_MB
    return context


class TerminalOpenView(LabAccessMixin, View):
    """Open a terminal on a node of the lab (write access; read-only users and Viewers get a
    403 from ``LabAccessMixin``). ``console``: the Console of the node instead:
    its serial console or the CLI of its kind."""

    access = Access.WRITE
    console = False

    def get(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Opened directly: the Access tab of the lab."""
        return redirect(_access_tab(self.lab))

    def post(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Open the session; answer its dialog (HTMX) or its page. A refusal is a toast."""
        node = get_object_or_404(Node.objects.select_related("template"), lab=self.lab, pk=node_id)
        try:
            session = open_session(
                self.lab,
                node,
                request.user,
                request.POST.get("cols"),
                request.POST.get("rows"),
                console=self.console,
            )
        except TerminalRefused as exc:
            if not is_htmx(request):
                messages.error(request, str(exc))
                return redirect(_access_tab(self.lab))
            response = HttpResponse("")
            response["HX-Reswap"] = "none"
            return hx_notify(response, str(exc), "error")
        if not is_htmx(request):
            return redirect(reverse("terminals:page", args=[session.token]))
        if request.POST.get("replace"):
            # Reconnect from a panel: only the panel is replaced, in the dialog or the page.
            return render(request, "terminal_session/partials/panel.html", session_context(session))
        return vary_on_htmx(
            render(request, "terminal_session/modal.html", session_context(session))
        )


class _SessionView(LoginRequiredMixin, View):
    """A call on one session: its user only (404 for anyone else), write access on its lab
    checked again (a share made read-only closes the session), the browser calls of the user
    counted (``TERMINAL_RATE_LIMIT_PER_USER``)."""

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Load the session of the token, check the user, the access and the rate limit."""
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        session = (
            TerminalSession.objects.select_related("lab", "lab__host", "node", "host")
            .filter(token=kwargs.get("token", ""), user=request.user)
            .first()
        )
        if session is None:
            raise Http404("No terminal matches the given query.")
        if not satisfies(effective_access(request.user, session.lab), Access.WRITE):
            if session.is_live:
                request_close(session, "write access on the lab was removed")
            raise PermissionDenied("Write access on this lab is needed for a terminal")
        wait = ratelimit.hit(ratelimit.TERMINAL_USER, str(request.user.pk))
        if wait:
            response = JsonResponse({"error": "Too many terminal calls, slow down."}, status=429)
            response["Retry-After"] = str(wait)
            return response
        self.session = session
        if request.method != "GET" or "after" in request.GET:
            touch_browser(session)
        return super().dispatch(request, *args, **kwargs)

    def read_json(self) -> dict:
        """Return the JSON object of the body, or ``{}``."""
        try:
            data = json.loads(self.request.body or b"{}")
        except ValueError, UnicodeDecodeError:
            return {}
        return data if isinstance(data, dict) else {}


class TerminalPageView(_SessionView):
    """``GET /terminals/<token>/``: the dialog for HTMX, else the terminal on a page of its
    own (Pop out)."""

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        """Render the dialog or the page."""
        context = session_context(self.session)
        if request.GET.get("resume") and not self.session.is_live:
            # The dialog a reloaded page attaches again: none when the session is over.
            return HttpResponse(status=204)
        if is_htmx(request):
            return vary_on_htmx(render(request, "terminal_session/modal.html", context))
        return vary_on_htmx(render(request, "terminal_session/page.html", context))


class TerminalEndedView(_SessionView):
    """``GET /terminals/<token>/ended``: the box of a session that is over (HTMX partial).

    Why it ended and Reconnect; for a capture, tcpdump's packet count (out of band, into the
    bar) and Download .pcap, or why there is no pcap, or "arrives in a moment" while the
    daemon may still send it (``PCAP_WAIT`` after the end): that box asks for itself again
    every 3 s, and the answer that settles it is a 286, so htmx stops asking. Opened
    directly, the URL goes to the terminal page.
    """

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        """Render the box."""
        if not is_htmx(request):
            return vary_on_htmx(redirect(reverse("terminals:page", args=[token])))
        session = self.session
        reason = (session.end_reason or GONE).rstrip(".")
        waiting = (
            session.is_capture
            and not session.pcap
            and not session.pcap_error
            and (session.ended_at is None or timezone.now() - session.ended_at < PCAP_WAIT)
        )
        context = {
            **session_context(session),
            "reason": f"{capfirst(reason)}.",
            "waiting": waiting,
        }
        response = render(request, "terminal_session/partials/ended.html", context)
        if request.GET.get("poll") and not waiting:
            response.status_code = STOP_POLLING
        return vary_on_htmx(response)


def _query_number(value: str | None, *, integer: bool) -> float | None:
    """Return the query parameter ``value`` as a finite number >= 0 (0 when absent), or None
    when it is not one (``inf``, ``nan``, ``-1``, ``1.5`` for an integer, text)."""
    if value is None or value == "":
        return 0
    try:
        number = int(value) if integer else float(value)
    except ValueError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _bad(message: str) -> JsonResponse:
    """Return the 400 answer of a parameter the page never sends."""
    return JsonResponse({"error": message}, status=400)


class TerminalOutputView(_SessionView):
    """``GET /terminals/<token>/output?after=<seq>&status=<known>&wait=<s>``: the output after
    chunk ``after`` and the state, by long-poll."""

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        """Answer the output (JSON)."""
        after = _query_number(request.GET.get("after"), integer=True)
        wait = _query_number(request.GET.get("wait"), integer=False)
        if after is None or wait is None:
            return _bad("'after' must be a chunk number and 'wait' a number of seconds.")
        answer = read_output(self.session, int(after), request.GET.get("status", ""), wait)
        return JsonResponse(answer)


class TerminalInputView(_SessionView):
    """``POST /terminals/<token>/input`` ``{"data": "<keystrokes>"}``: 204; 409 when the
    session is over, 413 / 429 when the input cannot be taken now."""

    def post(self, request: HttpRequest, token: str) -> HttpResponse:
        """Queue the keystrokes for the daemon."""
        if self.session.is_capture:
            return JsonResponse({"error": "A capture is read-only."}, status=409)
        data = self.read_json().get("data", "")
        if not isinstance(data, str):
            return JsonResponse({"error": "'data' must be text."}, status=400)
        try:
            add_input(self.session, data.encode("utf-8", "replace"))
        except SessionEnded as exc:
            return JsonResponse({"error": str(exc)}, status=409)
        except InputRefused as exc:
            return JsonResponse({"error": str(exc)}, status=429)
        return HttpResponse(status=204)


class TerminalResizeView(_SessionView):
    """``POST /terminals/<token>/resize`` ``{"cols": 120, "rows": 32}``: 204."""

    def post(self, request: HttpRequest, token: str) -> HttpResponse:
        """Record the size the browser shows."""
        if self.session.is_capture:
            # A capture has no terminal size: nothing to record.
            return HttpResponse(status=204)
        data = self.read_json()
        cols, rows = data.get("cols"), data.get("rows")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (cols, rows)):
            return _bad("'cols' and 'rows' must be integers.")
        resize(self.session, cols, rows)
        return HttpResponse(status=204)


class TerminalCloseView(_SessionView):
    """``POST /terminals/<token>/close``: end the session (the cross of the dialog, the dialog
    replaced). Leaving the page does not call it: a reload attaches the dialog again."""

    def post(self, request: HttpRequest, token: str) -> HttpResponse:
        """Ask the daemon to end the session."""
        if self.session.is_live:
            request_close(self.session, CLOSED_BY_USER)
        return HttpResponse(status=204)
