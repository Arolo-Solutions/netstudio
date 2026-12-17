"""Registries tab: add, edit, delete, test connection.

Dialogs load into ``#modal-container`` through htmx. A successful HTMX POST answers with the
Registries tab out of band (``hx-swap-oob``) plus the ``close-modal`` and ``notify`` events; an
invalid form comes back with status 422. Without htmx, the same URLs render a full page
and redirect to the Registries tab after a POST. Saving a registry tests it, so the Last test
column shows the result at once.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.catalog.images.forms import RegistryForm
from apps.catalog.images.services.registry import CheckResult, check_connection
from apps.catalog.images.services.registry_crud import RegistryCrud
from apps.catalog.images.views.library import registries_context
from apps.catalog.models import Registry
from apps.core.errors import Invalid
from apps.core.htmx import end_with_swap, hx_notify, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin

#: Fields the dialog's "Test connection" needs; errors on other fields do not stop a test.
_CONNECTION_FIELDS = ("url", "auth", "username", "secret")


def _registries_url() -> str:
    """URL of the Registries tab."""
    return reverse("images:list") + "?tab=registries"


def _done(request: HttpRequest, message: str, ok: bool = True) -> HttpResponse:
    """Answer a successful POST: refreshed tab and toast (htmx), or redirect with a message."""
    if not is_htmx(request):
        (messages.success if ok else messages.error)(request, message)
        return redirect(_registries_url())
    response = render(request, "registry/partials/oob_tab.html", registries_context())
    return end_with_swap(response, message, "success" if ok else "error")


def _saved(
    request: HttpRequest,
    registry: Registry,
    result: CheckResult,
    verb: str,
    *,
    back_to_pull: bool = False,
) -> HttpResponse:
    """Answer a registry saved and tested again by ``RegistryCrud`` (``result``), so its Last
    test column is current. The values may differ from the ones tested in the dialog,
    and a test result typed in the form could not be trusted: the saved values are tested.
    """
    if result.ok:
        message = f"Registry {registry.name} {verb}, connection OK"
    else:
        message = (
            f"Registry {registry.name} {verb}, but the connection test failed: {result.message}"
        )
    if back_to_pull and is_htmx(request):
        return _back_to_pull(request, registry, message, result.ok)
    return _done(request, message, ok=result.ok)


def _then(request: HttpRequest) -> dict:
    """What a registry dialog opened from the Pull dialog carries: ``then`` (``pull``), and the
    repository and tag typed there, so that Pull comes back with the new registry picked."""
    data = request.POST if request.method == "POST" else request.GET
    if data.get("then") != "pull":
        return {}
    return {
        "then": "pull",
        "then_repository": data.get("repository", "").strip(),
        "then_tag": data.get("tag", "").strip(),
    }


def _back_to_pull(request: HttpRequest, registry: Registry, message: str, ok: bool) -> HttpResponse:
    """The Pull dialog again, with ``registry`` picked and what was typed kept."""
    # Imported here: the pull views import the library views, as this module does.
    from apps.catalog.images.views.pull import _dialog, _dialog_context

    then = _then(request)
    values = {
        "registry": str(registry.pk),
        "repository": then["then_repository"],
        "tag": then["then_tag"],
    }
    response = _dialog(request, _dialog_context(values))
    return hx_notify(response, message, "success" if ok else "error")


def _form_response(
    request: HttpRequest, form: RegistryForm, registry: Registry | None, status: int = 200
) -> HttpResponse:
    """Render the registry dialog (htmx) or the registry form page."""
    context = {"form": form, "registry": registry, **_then(request)}
    template = "registry/form_modal.html" if is_htmx(request) else "registry/form.html"
    return vary_on_htmx(render(request, template, context, status=status))


class RegistryCreateView(RoleRequiredMixin, View):
    """Add a registry."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form; ``?url=`` fills the address (a registry an import needs)."""
        initial = {"url": request.GET["url"].strip()} if request.GET.get("url") else {}
        return _form_response(request, RegistryForm(initial=initial), None)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the registry, or show the errors."""
        try:
            registry, result = RegistryCrud(request.user).create(request.POST)
        except Invalid as error:
            return _form_response(request, error.form, None, status=422)
        return _saved(request, registry, result, "added", back_to_pull=_then(request) != {})


class RegistryEditView(RoleRequiredMixin, View):
    """Edit a registry; an empty password or token keeps the stored one."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form, without the secret."""
        registry = get_object_or_404(Registry, pk=pk)
        return _form_response(request, RegistryForm(instance=registry), registry)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save the changes, or show the errors."""
        registry = get_object_or_404(Registry, pk=pk)
        try:
            registry, result = RegistryCrud(request.user).update(pk, request.POST)
        except Invalid as error:
            return _form_response(request, error.form, registry, status=422)
        return _saved(request, registry, result, "saved")


class RegistryDeleteView(RoleRequiredMixin, View):
    """Delete a registry. Images pulled from it stay in the library."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation."""
        registry = get_object_or_404(Registry, pk=pk)
        context = {"registry": registry, "image_count": registry.images.live().count()}
        template = (
            "registry/delete_modal.html" if is_htmx(request) else "registry/confirm_delete.html"
        )
        return vary_on_htmx(render(request, template, context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the registry; its images lose their registry link (``SET_NULL``)."""
        get_object_or_404(Registry, pk=pk)
        name = RegistryCrud(request.user).delete(pk)
        return _done(request, f"Registry {name} deleted")


class RegistryTestView(RoleRequiredMixin, View):
    """Test a saved registry with its stored credentials and record the result."""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Run the test, then refresh the tab with the result."""
        get_object_or_404(Registry, pk=pk)
        registry, result = RegistryCrud(request.user).test(pk)
        message = "Connection OK" if result.ok else result.message
        return _done(request, f"{registry.name}: {message}", ok=result.ok)


class RegistryFormTestView(RoleRequiredMixin, View):
    """Test the values typed in the registry dialog, before saving them.

    On edit (``registry`` in the POST data), an empty password or token means the stored one,
    as long as the URL is the saved one: the form refuses to send it to another host.
    Nothing is saved: the result shows in the dialog.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        """Validate the typed values, test them and render the result callout."""
        registry = None
        if request.POST.get("registry", "").isdigit():
            registry = get_object_or_404(Registry, pk=int(request.POST["registry"]))
        form = RegistryForm(request.POST, instance=registry)
        result = None
        # Only the connection values matter here: a missing name does not stop a test.
        problems = [
            f"{form[name].label}: {error}"
            for name in _CONNECTION_FIELDS
            for error in form.errors.get(name, [])
        ]
        if not problems:
            result = check_connection(*form.connection_values())
        if not is_htmx(request):
            if result is None:
                messages.error(request, "Check the URL and the credentials, then test again")
            else:
                (messages.success if result.ok else messages.error)(request, result.message)
            return redirect(_registries_url())
        context = {"result": result, "form": form, "problems": problems}
        return vary_on_htmx(render(request, "registry/partials/test_result.html", context))
