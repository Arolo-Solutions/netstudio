"""Port forward rules of a lab (``/labs/<id>/forwards/...``), write access.

The add dialog opens from the Access tab and from the node panel of the map (``?node=`` picks
the node, ``?next=map`` comes back to the map). An invalid POST comes back as the dialog with
status 422. After a change the lab page reloads on the tab the user came from (``HX-Redirect``
with a toast), so the header chip of pending changes is up to date. Every GET outside HTMX goes
to the Access tab.
"""

from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.errors import Conflict, Invalid, NotFound
from apps.core.htmx import hx_go, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.forms import PortForwardForm
from apps.labs.models import PortForward
from apps.labs.services.access import Access
from apps.labs.services.forward_crud import ForwardCrud
from apps.labs.services.forwards import (
    bgp_warning,
    effect_text,
    rule_name,
)
from apps.labs.views.common import done, lab_url

#: Tabs a forward change can come back to.
NEXT_TABS = ("access", "map")


def next_tab(request: HttpRequest) -> str:
    """Return the tab to go back to after a change (``next`` in the query or the form)."""
    value = request.POST.get("next") or request.GET.get("next")
    return value if value in NEXT_TABS else "access"


class _ForwardView(LabAccessMixin, View):
    """A change of the port forwards of the lab (write access)."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int, **kwargs) -> HttpResponse:
        """The rules live on the Access tab."""
        return redirect(lab_url(self.lab, "access"))

    def rule(self, forward_id: int) -> PortForward:
        """Return the rule ``forward_id`` of the lab, or 404."""
        rules = PortForward.objects.select_related("node")
        return get_object_or_404(rules, pk=forward_id, lab=self.lab)

    def refused(self, request: HttpRequest, message: str) -> HttpResponse:
        """Go back to the Access tab with ``message`` as an error."""
        messages.error(request, message)
        return done_error(request, lab_url(self.lab, next_tab(request)))


def done_error(request: HttpRequest, url: str) -> HttpResponse:
    """Reload ``url`` after an error message was queued (``HX-Redirect`` for HTMX)."""
    return hx_go(request, url)


class ForwardAddView(_ForwardView):
    """Add a rule: the dialog, then the rule saved by ``change_forwards``."""

    def get(self, request: HttpRequest, lab_id: int, **kwargs) -> HttpResponse:
        """Render the dialog for HTMX, with the node of ``?node=`` picked; else the Access tab."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "access"))
        initial = {}
        if request.GET.get("node", "").isdigit():
            initial["node"] = int(request.GET["node"])
        return self.render_modal(request, PortForwardForm(lab=self.lab, initial=initial))

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Save the rule, or come back with the reason it was refused."""
        try:
            change = ForwardCrud(request.user).add(self.lab.pk, request.POST.dict())
        except Invalid as error:
            form = error.form
        except NotFound:
            form = PortForwardForm(request.POST, lab=self.lab)
            form.is_valid()
        else:
            return done(request, lab_url(self.lab, next_tab(request)), _added(change))
        if not is_htmx(request):
            return self.refused(request, "The port forward was not saved: check the fields.")
        return self.render_modal(request, form, status=422)

    def render_modal(self, request: HttpRequest, form, status: int = 200) -> HttpResponse:
        """Render the add dialog."""
        context = {
            "lab": self.lab,
            "form": form,
            "effect_text": effect_text(self.lab),
            "next": next_tab(request),
            "services": COMMON_SERVICES,
            "bgp": bgp_warning(form["node_port"].value()),
            "gateway_on": bool(settings.GATEWAY_DOMAIN),
            "gateway_domain": settings.GATEWAY_DOMAIN,
        }
        response = render(request, "lab/forward_modal.html", context, status=status)
        return vary_on_htmx(response)


class ForwardHintView(_ForwardView):
    """``GET /labs/<id>/forwards/hint?node_port=``: the BGP warning of the add dialog for the
    node port typed (``lab/partials/forward_bgp.html``). Opened directly: the Access tab."""

    def get(self, request: HttpRequest, lab_id: int, **kwargs) -> HttpResponse:
        """Render the warning, hidden unless the port is the BGP one."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "access"))
        context = {"bgp": bgp_warning(request.GET.get("node_port"))}
        return vary_on_htmx(render(request, "lab/partials/forward_bgp.html", context))


#: Usual forwards offered as one-click choices: label, port, protocol, description.
COMMON_SERVICES = (
    ("SSH 22", 22, "tcp", "SSH"),
    ("NETCONF 830", 830, "tcp", "NETCONF"),
    ("gNMI 57400", 57400, "tcp", "gNMI"),
    ("HTTPS 443", 443, "tcp", "Web UI"),
    ("SNMP 161/udp", 161, "udp", "SNMP"),
    ("BGP 179", 179, "tcp", "BGP"),
)


def _added(change) -> str:
    """Return the toast of a rule added."""
    rule = change.added[0]
    if change.pending:
        return (
            f"Port forward saved as pending: {rule_name(rule)}. It works after the next start"
            " (after a stop, not a pause) or Apply now."
        )
    return f"Port forward saved: {rule_name(rule)}, published at the next start"


class ForwardWebView(_ForwardView):
    """``/labs/<id>/forwards/<forward_id>/web``: whether a rule is a web app of the lab gateway
    (issue #4). Applies at once, no restart; write access."""

    def get(self, request: HttpRequest, lab_id: int, forward_id: int = 0) -> HttpResponse:
        """Render the dialog for HTMX; else the Access tab."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "access"))
        return self.render_modal(request, self.rule(forward_id))

    def post(self, request: HttpRequest, lab_id: int, forward_id: int) -> HttpResponse:
        """Save the choice and reload the tab with a toast."""
        try:
            rule = ForwardCrud(request.user).set_web(
                self.lab.pk, forward_id, request.POST.get("web")
            )
        except Invalid as error:
            if not is_htmx(request):
                return self.refused(request, str(error))
            return self.render_modal(request, self.rule(forward_id), str(error), status=422)
        label = PortForward.Web(rule.web).label
        message = f"Web app of {rule_name(rule)}: {label}. The gateway follows in a few seconds."
        return done(request, lab_url(self.lab, next_tab(request)), message)

    def render_modal(
        self, request: HttpRequest, rule: PortForward, error: str = "", status: int = 200
    ) -> HttpResponse:
        """Render the dialog with the three choices and the address the rule gets as a web app
        (the naming of the routes file: a second web port of the node carries its port)."""
        from apps.gateway.services.display import address_if_web

        context = {
            "lab": self.lab,
            "rule": rule,
            "choices": PortForward.Web.choices,
            "address": address_if_web(rule),
            "error": error,
            "next": next_tab(request),
        }
        response = render(request, "lab/forward_web_modal.html", context, status=status)
        return vary_on_htmx(response)


class ForwardRemoveView(_ForwardView):
    """Remove a rule: deleted, or ``pending_remove`` on a deployed lab."""

    def post(self, request: HttpRequest, lab_id: int, forward_id: int) -> HttpResponse:
        """Remove the rule."""
        try:
            rule, pending = ForwardCrud(request.user).remove(self.lab.pk, forward_id)
        except Conflict as error:
            return self.refused(request, str(error))
        if pending:
            message = (
                f"Removal saved as pending: {rule_name(rule)}."
                " It still works until the next start or Apply now."
            )
        else:
            message = f"Port forward removed: {rule_name(rule)}"
        return done(request, lab_url(self.lab, next_tab(request)), message)


class ForwardDiscardView(_ForwardView):
    """Discard the pending change of one rule."""

    def post(self, request: HttpRequest, lab_id: int, forward_id: int) -> HttpResponse:
        """Put the rule back as it is deployed."""
        try:
            rule, status = ForwardCrud(request.user).discard(self.lab.pk, forward_id)
        except Conflict as error:
            return self.refused(request, str(error))
        if status == PortForward.Status.PENDING_ADD:
            message = f"Change discarded: {rule_name(rule)} is not added"
        else:
            message = f"Change discarded: {rule_name(rule)} is back as deployed"
        return done(request, lab_url(self.lab, next_tab(request)), message)


class ForwardDiscardAllView(_ForwardView):
    """Discard every pending change of the lab (Access tab "Discard all")."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Put every pending rule back as it is deployed."""
        try:
            count = ForwardCrud(request.user).discard_all(self.lab.pk)
        except Conflict as error:
            return self.refused(request, str(error))
        message = f"{count} pending change{'s' if count > 1 else ''} discarded"
        return done(request, lab_url(self.lab, next_tab(request)), message)
