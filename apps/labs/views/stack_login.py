"""Change the login shown for a stack instance from the Nodes tab, in any lab state (review
2026-11-09).

Write access. The dialog opens for HTMX; a GET outside HTMX goes to the Nodes tab. An
invalid POST comes back as the dialog with status 422; a saved login reloads the Nodes tab with
a toast.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.errors import Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.forms import NodeLoginForm
from apps.labs.models import LabStack
from apps.labs.services.access import Access
from apps.labs.services.login_crud import LoginCrud
from apps.labs.views.common import done, lab_url


class StackLoginView(LabAccessMixin, View):
    """The login dialog of one stack instance, then the login saved by
    ``LoginCrud.set_instance``, as the REST API and the MCP tools save it."""

    access = Access.WRITE

    def instance(self, instance_id: int) -> LabStack:
        """Return stack instance ``instance_id`` of the lab, or 404."""
        return get_object_or_404(
            LabStack.objects.select_related("stack"), pk=instance_id, lab=self.lab
        )

    def get(self, request: HttpRequest, lab_id: int, instance_id: int) -> HttpResponse:
        """Render the dialog with the login of the instance for HTMX; else the Nodes tab."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "nodes"))
        instance = self.instance(instance_id)
        form = NodeLoginForm(
            initial={"username": instance.login_username, "password": instance.login_password}
        )
        return self.render_modal(request, instance, form)

    def post(self, request: HttpRequest, lab_id: int, instance_id: int) -> HttpResponse:
        """Save the login, or come back with the reason it was refused."""
        instance = self.instance(instance_id)
        data = {key: request.POST.get(key, "") for key in ("username", "password")}
        try:
            change = LoginCrud(request.user).set_instance(self.lab.pk, instance.pk, data)
        except Invalid as error:
            if not is_htmx(request):
                return redirect(lab_url(self.lab, "nodes"))
            return self.render_modal(request, instance, error.form, status=422)
        return done(request, lab_url(self.lab, "nodes"), _toast(change))

    def render_modal(self, request, instance: LabStack, form, status: int = 200) -> HttpResponse:
        """Render the dialog."""
        context = {"lab": self.lab, "instance": instance, "form": form}
        response = render(request, "lab/stack_login_modal.html", context, status=status)
        return vary_on_htmx(response)


def _toast(change) -> str:
    """Return the toast of a saved login."""
    instance = change.instance
    if not change.changed:
        return f"Login of {instance.name} unchanged"
    if instance.login_username:
        return f"Login of {instance.name} saved: {instance.login_username}"
    return f"Login of {instance.name} back to the login of {instance.stack.name}"
