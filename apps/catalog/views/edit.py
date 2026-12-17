"""New template and template page.

One page for both: the form on the left, the palette preview and the usage on the right.
Saving applies to nodes created afterwards; existing nodes keep their settings. Picking a kind
or a category posts the form to ``TemplateRefillView``, which sends back the fields filled from
them (``apps.catalog.services.template_refill``).
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.forms import TemplateEditor
from apps.catalog.models import Template, TemplatePortForward, TemplateService
from apps.catalog.services import templates
from apps.catalog.services.template_crud import TemplateCrud
from apps.core.errors import Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def _context(editor: TemplateEditor) -> dict:
    """Context of the template page and of its fields partial."""
    template = editor.template
    saved = Template.objects.get(pk=template.pk) if template.pk else None
    refill = editor.refill
    return {
        "editor": editor,
        "form": editor.form,
        "template": saved,
        "usage": templates.usage(saved) if saved else templates.Usage(),
        "palette_icon": templates.CATEGORY_ICONS.get(saved.category, "box") if saved else "box",
        "group_title": templates.GROUP_TITLES.get(saved.category, "") if saved else "",
        "protocols": TemplatePortForward.Protocol.values,
        "webs": TemplatePortForward.Web.choices,
        "service_choices": TemplateService.Service.choices,
        "refill_url": reverse("templates:refill", args=[saved.pk] if saved else []),
        "marks": editor.marks,
        "swap": refill.blocks if refill else set(),
        "kind_note": refill.note if refill else "",
        # The head of a saved template: its interfaces, first to last.
        "if_range": (
            f"{saved.interface_name(1)} to {saved.interface_name(saved.if_max)}"
            if saved and saved.if_max
            else ""
        ),
    }


def _render(request: HttpRequest, editor: TemplateEditor, status: int = 200) -> HttpResponse:
    """Render the template page for ``editor``."""
    return render(request, "template/form.html", _context(editor), status=status)


class TemplateCreateView(RoleRequiredMixin, View):
    """Add a template to the catalog."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form, with 22/tcp proposed as port forward."""
        return _render(request, TemplateEditor())

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the template, or show the errors (422)."""
        try:
            template = TemplateCrud(request.user).save(request.POST, request.FILES)
        except Invalid as error:
            return _render(request, error.form, status=422)
        messages.success(request, f"Template {template.name} saved")
        return redirect("templates:detail", pk=template.pk)


class TemplateDetailView(RoleRequiredMixin, View):
    """The template page: edit a template, see where it is used."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form filled with the template."""
        template = get_object_or_404(Template, pk=pk)
        return _render(request, TemplateEditor(instance=template))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save the changes, or show the errors (422)."""
        get_object_or_404(Template, pk=pk)
        try:
            template = TemplateCrud(request.user).save(request.POST, request.FILES, pk)
        except Invalid as error:
            return _render(request, error.form, status=422)
        messages.success(request, f"Template {template.name} saved")
        return redirect("templates:detail", pk=template.pk)


class TemplateRefillView(RoleRequiredMixin, View):
    """Fill the template form from the kind or the category just picked.

    The page posts the whole form (files left out) when the kind or the category changes. An
    htmx request gets the fields partial, whose blocks that may change are swapped out of band
    (``swap``); a plain POST gets the whole page, filled. Nothing is saved.
    """

    def get(self, request: HttpRequest, pk: int | None = None) -> HttpResponse:
        """Nothing to fill without the form: back to the template page."""
        return redirect("templates:detail", pk=pk) if pk else redirect("templates:new")

    def post(self, request: HttpRequest, pk: int | None = None) -> HttpResponse:
        """Fill the posted form and show it again, without saving or checking it."""
        template = get_object_or_404(Template, pk=pk) if pk else None
        editor = TemplateEditor.refilled(request.POST, instance=template)
        if is_htmx(request):
            response = render(request, "template/partials/form_fields.html", _context(editor))
        else:
            response = _render(request, editor)
        return vary_on_htmx(response)
