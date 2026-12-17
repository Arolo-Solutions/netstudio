"""New lab and import dialogs (``/labs/new``, ``/labs/import``).

GET returns the modal for HTMX (``#modal-container``); opened directly, it goes back to the lab
list, where the dialogs have their buttons. An invalid POST comes back as the modal with
status 422.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.hosts.models import Host
from apps.labs.forms import LabCreateForm, LabImportForm
from apps.labs.services.access import is_administrator
from apps.labs.services.crud import ImportRefused, LabCrud
from apps.labs.services.labs import auto_host, host_choices
from apps.labs.views.common import done, lab_url, posted
from apps.labs.views.list import CREATOR_ROLES


class _LabDialogView(RoleRequiredMixin, View):
    """A dialog of the lab list, for administrators and lab users."""

    roles = CREATOR_ROLES
    template_name = ""
    form_class = LabCreateForm

    def render_modal(self, request: HttpRequest, form, status: int = 200, **extra) -> HttpResponse:
        """Render the modal with ``form`` and the host choices.

        ``no_open_host``: no host can take a new lab; the dialog says so and where to go.
        ``auto_host``: the host the Automatic choice of the new lab dialog names (None: none).
        """
        choices = host_choices(request.user)
        context = {
            "form": form,
            "host_choices": choices,
            "auto_host": auto_host(choices),
            "no_open_host": not any(choice.open for choice in choices),
            # Hosts exist, and this user may use none.
            "no_allowed_host": not choices and Host.objects.exists(),
            "user_is_admin": is_administrator(request.user),
            **extra,
        }
        return vary_on_htmx(render(request, self.template_name, context, status=status))

    def refused(self, request: HttpRequest, form, message: str) -> HttpResponse:
        """Show the errors: in the modal for HTMX, as a message on the lab list otherwise."""
        if is_htmx(request):
            return self.render_modal(request, form, status=422)
        messages.error(request, message)
        return redirect("core:home")

    def make_form(self, request: HttpRequest, *args):
        """Return the form of the dialog."""
        return self.form_class(*args)

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the modal for HTMX, else go back to the lab list."""
        if not is_htmx(request):
            return redirect("core:home")
        return self.render_modal(request, self.make_form(request))


class LabCreateView(_LabDialogView):
    """Create an empty lab in ``draft`` state on the chosen host (Create)."""

    template_name = "lab/new_modal.html"
    form_class = LabCreateForm

    def make_form(self, request: HttpRequest, *args):
        """The access choice offers every user but the one creating the lab."""
        return LabCreateForm(*args, owner=request.user)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the lab with its access choice and open it in the studio."""
        data = posted(request, lists=("shared_with",))
        try:
            lab = LabCrud(request.user).create(data, request.POST)
        except Invalid as error:
            return self.refused(request, error.form, "The lab was not created: check the fields.")
        return done(request, reverse("labs:studio", args=[lab.pk]), f"Lab {lab.name} created")


class LabImportView(_LabDialogView):
    """New lab from a ``.clab.yml`` file or a zip, on the chosen host (Import).

    The import itself is ``labs.services.importing.import_topology`` (shared with the public
    API): the external network is picked in the dialog, or the one the file names by
    default. Errors (unknown kinds, a file that is not
    a topology, a name already used on the host, a topology the database cannot store) come
    back in the modal; warnings (what the file had and the lab does not) are summed up in one
    toast on the page of the new lab.
    """

    template_name = "lab/import_modal.html"
    form_class = LabImportForm

    def make_form(self, request: HttpRequest, *args):
        """The labs the file may replace are the ones the user can edit."""
        return LabImportForm(*args, user=request.user)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Check the form, then import the file (``import_topology``)."""
        try:
            outcome = LabCrud(request.user).import_(posted(request), request.FILES.get("file"))
        except ImportRefused as error:
            if error.outcome.errors:
                return self.not_imported(
                    request, error.form, error.outcome.errors, error.outcome.warnings
                )
            return self.refused(request, error.form, error.outcome.name_error)
        except Invalid as error:
            return self.refused(request, error.form, "The lab was not imported: check the fields.")
        if outcome.notes:
            messages.warning(request, f"Check the imported lab: {'; '.join(outcome.notes)}.")
        verb = "replaced" if posted(request).get("replace") else "imported as draft"
        return done(request, lab_url(outcome.lab), f"Lab {outcome.lab.name} {verb}")

    def not_imported(self, request: HttpRequest, form, errors: list, warnings=()) -> HttpResponse:
        """Show the modal again with the import errors and warnings (status 422)."""
        if not is_htmx(request):
            for notice in errors:
                messages.error(request, str(notice))
            return redirect("core:home")
        return self.render_modal(
            request, form, status=422, import_errors=errors, import_warnings=warnings
        )
