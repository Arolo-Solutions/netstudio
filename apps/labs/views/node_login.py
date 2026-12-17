"""Change the login of a node from the Nodes tab, in any lab state.

Write access. The dialog opens for HTMX; a GET outside HTMX goes to the Nodes tab. An
invalid POST comes back as the dialog with status 422; a saved login reloads the Nodes tab with
a toast.
"""

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.errors import Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.forms import NodeLoginForm
from apps.labs.models import Node
from apps.labs.services.access import Access
from apps.labs.services.login_crud import LoginCrud
from apps.labs.services.node_login import login_effect
from apps.labs.views.common import done, lab_url


class NodeLoginView(LabAccessMixin, View):
    """The login dialog of one node, then the login saved by ``LoginCrud.set_node``, as the REST
    API and the MCP tools save it."""

    access = Access.WRITE

    def node(self, node_id: int) -> Node:
        """Return node ``node_id`` of the lab, or 404 (apps have no login)."""
        nodes = Node.objects.select_related("template")
        node = get_object_or_404(nodes, pk=node_id, lab=self.lab)
        if node.template.is_app:
            raise Http404("An app has no login.")
        return node

    def get(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Render the dialog with the node login for HTMX; else the Nodes tab."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "nodes"))
        node = self.node(node_id)
        form = NodeLoginForm(
            initial={"username": node.credentials_username, "password": node.credentials_password}
        )
        return self.render_modal(request, node, form)

    def post(self, request: HttpRequest, lab_id: int, node_id: int) -> HttpResponse:
        """Save the login, or come back with the reason it was refused."""
        node = self.node(node_id)
        data = {key: request.POST.get(key, "") for key in ("username", "password")}
        try:
            change = LoginCrud(request.user).set_node(self.lab.pk, node.pk, data)
        except Invalid as error:
            if not is_htmx(request):
                return redirect(lab_url(self.lab, "nodes"))
            return self.render_modal(request, node, error.form, status=422)
        return done(request, lab_url(self.lab, "nodes"), _toast(change))

    def render_modal(self, request, node: Node, form, status: int = 200) -> HttpResponse:
        """Render the dialog."""
        context = {
            "lab": self.lab,
            "node": node,
            "form": form,
            "template_login": node.template.login_hint,
            "effect_text": login_effect(self.lab),
        }
        response = render(request, "lab/node_login_modal.html", context, status=status)
        return vary_on_htmx(response)


def _toast(change) -> str:
    """Return the toast of a saved login."""
    node = change.node
    if not change.changed:
        return f"Login of {node.name} unchanged"
    if node.credentials_username:
        return f"Login of {node.name} saved: {node.credentials_username}"
    return f"Login of {node.name} back to the template login"
