"""Lab page (``/labs/<id>/?tab=``) and its Settings tab."""

from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.core.errors import Conflict, Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.services.access import Access
from apps.labs.services.crud import SETTINGS_KEYS, LabCrud
from apps.labs.views.common import done, lab_context, lab_url, posted, selected_tab


class LabDetailView(LabAccessMixin, View):
    """The page of one lab. ``?tab=`` picks the tab; HTMX tab clicks get only its content."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the page, or the tab fragment for HTMX."""
        tab = selected_tab(request)
        context = lab_context(request, self.lab, self.lab_access, tab)
        if is_htmx(request) and request.headers.get("HX-Target") == "tab-content":
            return vary_on_htmx(render(request, context["tab_template"], context))
        return vary_on_htmx(render(request, "lab/detail.html", context))


class LabClabYamlView(LabAccessMixin, View):
    """Download the generated ``.clab.yml`` of the lab (Topology tab, read access)."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the file as an attachment named ``<lab>.clab.yml``."""
        name, text = LabCrud(request.user).clab_yaml(self.lab.pk)
        response = HttpResponse(text, content_type="application/yaml; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{name}.clab.yml"'
        return response


class LabExportView(LabAccessMixin, View):
    """Export the lab (More menu, read access): ``.clab.yml`` and startup configs."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return ``<lab>.zip``."""
        name, content = LabCrud(request.user).export(self.lab.pk)
        response = HttpResponse(content, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{name}.zip"'
        return response


class _SettingsFormView(LabAccessMixin, View):
    """Save one form of the Settings tab (write access). GET goes to the tab."""

    access = Access.WRITE

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """The form lives on the Settings tab."""
        return redirect(lab_url(self.lab, "settings"))

    def invalid(self, request: HttpRequest, **forms) -> HttpResponse:
        """Render the Settings tab with the form in error, status 422."""
        self.lab.refresh_from_db()
        context = lab_context(request, self.lab, self.lab_access, "settings")
        context.update(forms)
        template = "lab/partials/tab_settings.html" if is_htmx(request) else "lab/detail.html"
        return vary_on_htmx(render(request, template, context, status=422))


class LabSettingsView(_SettingsFormView):
    """Save name, description, tags and the image update setting."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Validate and save; the tab comes back with errors on 422."""
        data = posted(request, flags=("update_images_at_start",))
        data = {key: data[key] for key in SETTINGS_KEYS if key in data}
        try:
            LabCrud(request.user).update(self.lab.pk, data)
        except (Invalid, Conflict) as error:
            # A start can begin after the form was checked: the form then has the new state.
            return self.invalid(request, form=error.form)
        return done(request, lab_url(self.lab, "settings"), "Settings saved")


class LabNetworkView(_SettingsFormView):
    """Save the management network settings, only while the lab is stopped."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Validate and save; refused while the lab is deployed."""
        data = posted(request, flags=("mgmt_outbound",))
        data = {key: data[key] for key in ("mgmt_network", "mgmt_outbound") if key in data}
        data.setdefault("mgmt_network", "")
        try:
            LabCrud(request.user).update(self.lab.pk, data)
        except (Invalid, Conflict) as error:
            return self.invalid(request, network_form=error.form)
        return done(request, lab_url(self.lab, "settings"), "Management network saved")
