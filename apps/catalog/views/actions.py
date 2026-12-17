"""Enable, disable and delete a template.

Disable and delete ask for confirmation in a dialog loaded into ``#modal-container``. From the
list, the POST goes through htmx and answers with the refreshed groups out of band, plus the
``close-modal`` and ``notify`` events. From the template page (``from_page`` in the POST data)
the form posts through htmx too and the page loads again with a message: the template page, or
the list after a delete. Without htmx, a redirect to the same page.
"""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views import View

from apps.catalog.models import Template
from apps.catalog.services import templates
from apps.catalog.services.template_crud import TemplateCrud
from apps.catalog.views.list import groups_context
from apps.core.errors import Conflict
from apps.core.htmx import end_with_reload, end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _done(
    request: HttpRequest, message: str, page: Template | None, ok: bool = True
) -> HttpResponse:
    """Answer a POST: refreshed groups and toast (htmx from the list), else a redirect.

    ``page`` is the template page to go back to when the action came from it (None after a
    delete: back to the list).
    """
    from_page = request.POST.get("from_page") == "1"
    status = "success" if ok else "error"
    if from_page or not is_htmx(request):
        back = reverse("templates:list")
        if from_page and page is not None:
            back = reverse("templates:detail", args=[page.pk])
        return end_with_reload(request, back, message, status)
    context = {**groups_context(request), "oob": True}
    response = render(request, "template/partials/groups.html", context)
    return end_with_swap(response, message, status)


def _confirm(request: HttpRequest, template: Template, action: str) -> HttpResponse:
    """Render the confirmation dialog (htmx) or page of ``action``."""
    context = {
        "template": template,
        "usage": templates.usage(template),
        "from_page": request.GET.get("from") == "page",
        "action": action,
    }
    name = f"{action}_modal" if is_htmx(request) else f"confirm_{action}"
    return vary_on_htmx(render(request, f"template/{name}.html", context))


class TemplateDisableView(RoleRequiredMixin, View):
    """Disable a template: it leaves the studio palette, labs keep their nodes."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation."""
        return _confirm(request, get_object_or_404(Template, pk=pk), "disable")

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Disable the template."""
        get_object_or_404(Template, pk=pk)
        template = TemplateCrud(request.user).set_enabled(pk, False)
        return _done(request, f"Template {template.name} disabled", template)


class TemplateEnableView(RoleRequiredMixin, View):
    """Enable a template again (no confirmation: it is harmless)."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Enable the template."""
        get_object_or_404(Template, pk=pk)
        template = TemplateCrud(request.user).set_enabled(pk, True)
        return _done(request, f"Template {template.name} enabled", template)


class TemplateDeleteView(RoleRequiredMixin, View):
    """Delete an unused template; a used one can only be disabled."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation, or explain why the template cannot be deleted."""
        return _confirm(request, get_object_or_404(Template, pk=pk), "delete")

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the template, unless a lab uses it."""
        template = get_object_or_404(Template, pk=pk)
        try:
            TemplateCrud(request.user).delete(pk)
        except Conflict as refused:
            return _done(request, refused.message, template, ok=False)
        return _done(request, f"Template {template.name} deleted", None)
