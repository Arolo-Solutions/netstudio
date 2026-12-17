"""Stacks: new stack, stack page, enable, disable, delete.

One page for new and existing stacks: an Overview that reads the saved stack as a sheet
(``stack_overview``), then a form with the identity, the tool settings and one card per member, the
errors of the definition in the callout and its warnings (an image not in the library yet) after the
save. Administrators only, like the templates.
Disable and enable need no confirmation (a stack in use keeps its instances); delete asks in a
dialog, and is refused while a lab uses the stack. Like the templates: from the list, the POST
goes through htmx and answers with the refreshed groups out of band, a toast and the dialog
closed. From the stack page (``from_page`` in the POST data) the form posts through htmx too,
and the stack page (the list after a delete) loads again with a message; without htmx, a
redirect to the same page.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.forms import StackForm
from apps.catalog.forms.stack import MEMBER_ICON_CHOICES
from apps.catalog.models import Stack, Template
from apps.catalog.services import stack_overview, stacks
from apps.catalog.services.crud import StackCrud
from apps.catalog.views.list import groups_context
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_reload, end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _render(
    request: HttpRequest, form: StackForm, stack: Stack | None, status: int = 200
) -> HttpResponse:
    """Render the stack page for ``form``."""
    context = {
        "form": form,
        "stack": stack,
        "usage": stacks.usage(stack) if stack else stacks.StackUsage(),
        "app_templates": [t for t in Template.objects.order_by("name") if t.is_app],
        "icon_choices": MEMBER_ICON_CHOICES,
        "pack_data": [],
        "steps_catalog": form.steps_catalog(),
        "provisioning": stacks.last_provisioning(stack) if stack else [],
        "overview": stack_overview.context(stack) if stack else None,
        "connection": stack_overview.connection(stack, form.connection_has_error),
    }
    return render(request, "stack/form.html", context, status=status)


def _saved(request: HttpRequest, stack: Stack) -> HttpResponse:
    """Go to the stack page after a save, with its warnings."""
    messages.success(request, f"Stack {stack.name} saved")
    for warning in stack.form_warnings:
        messages.warning(request, warning)
    return redirect("stacks:detail", pk=stack.pk)


def _done(request: HttpRequest, message: str, back: str, ok: bool = True) -> HttpResponse:
    """Answer an enable, disable or delete: refreshed groups and toast (htmx from the list),
    else a message and ``back`` loaded (the stack page, or the list after a delete)."""
    status = "success" if ok else "error"
    if request.POST.get("from_page") == "1" or not is_htmx(request):
        return end_with_reload(request, back, message, status)
    context = {**groups_context(request), "oob": True}
    response = render(request, "template/partials/groups.html", context)
    return end_with_swap(response, message, status)


class StackCreateView(RoleRequiredMixin, View):
    """Add a stack to the catalog."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form, with one member to fill."""
        form = StackForm(initial={"logo": Stack.Logo.AROLO})
        return _render(request, form, None)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the stack, or show the errors (422)."""
        try:
            stack = StackCrud(request.user).save(request.POST)
        except Invalid as error:
            return _render(request, error.form, None, status=422)
        return _saved(request, stack)


class StackDetailView(RoleRequiredMixin, View):
    """The stack page: edit its definition, see where it is used."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form filled with the stack."""
        stack = get_object_or_404(Stack, pk=pk)
        return _render(request, StackForm(instance=stack), stack)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save the changes, or show the errors (422)."""
        get_object_or_404(Stack, pk=pk)
        try:
            stack = StackCrud(request.user).save(request.POST, pk)
        except Invalid as error:
            return _render(request, error.form, Stack.objects.get(pk=pk), status=422)
        return _saved(request, stack)


class StackEnableView(RoleRequiredMixin, View):
    """Show the stack in the studio palette again, or hide it (``enabled``, set by the URL)."""

    enabled = True

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Enable or disable the stack."""
        get_object_or_404(Stack, pk=pk)
        stack = StackCrud(request.user).set_enabled(pk, self.enabled)
        verb = "enabled" if self.enabled else "disabled"
        from_page = request.POST.get("from_page") == "1"
        back = reverse("stacks:detail", args=[stack.pk]) if from_page else reverse("templates:list")
        return _done(request, f"Stack {stack.name} {verb}", back)


class StackDeleteView(RoleRequiredMixin, View):
    """Delete an unused stack."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation: a dialog through htmx, a page otherwise. ``from=page``: asked
        from the stack page, which the answer leaves for the list."""
        stack = get_object_or_404(Stack, pk=pk)
        context = {
            "stack": stack,
            "usage": stacks.usage(stack),
            "from_page": request.GET.get("from") == "page",
        }
        name = "stack/delete_modal.html" if is_htmx(request) else "stack/confirm_delete.html"
        return vary_on_htmx(render(request, name, context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the stack, unless a lab uses it (then back to its page with the reason)."""
        stack = get_object_or_404(Stack, pk=pk)
        try:
            StackCrud(request.user).delete(pk)
        except Conflict as exc:
            return _done(request, str(exc), reverse("stacks:detail", args=[stack.pk]), ok=False)
        return _done(request, f"Stack {stack.name} deleted", reverse("templates:list"))
