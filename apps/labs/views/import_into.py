"""Import a ``.clab.yml`` or a zip into an existing lab, from the menu of the lab (review
2026-11-09).

Two steps in one dialog: the file is read and what it would change is shown (a dry run of
``LabCrud.import_into``: nodes, links, port forwards, configurations); the file waits in the
cache under a token until the user confirms, then ``LabCrud.import_into`` replaces the topology
of the lab, the service the REST API and the MCP tools call too. A running lab takes a file
that changes only its port forwards (pending until the next start) and its configurations (new
versions, used at the next boot); anything else asks to stop the lab first.

Every refusal answers the dialog with status 422, as every form of the app, so that the page
swaps it: the dialog says which one it is (an operation in progress on the lab, a file no
longer kept, an error of the file).
"""

import secrets

from django.contrib import messages
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.core.args import as_upload
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.forms import ClabFileForm
from apps.labs.models import Lab
from apps.labs.services.access import Access
from apps.labs.services.crud import ImportRefused, LabCrud
from apps.labs.services.importing import IMPORTABLE
from apps.labs.views.common import done, lab_url

#: How long the file waits for the confirmation, in seconds.
TOKEN_SECONDS = 15 * 60


def _key(lab: Lab, user, token: str) -> str:
    """Cache key of a file waiting for its confirmation: one lab, one user."""
    return f"lab-import:{lab.pk}:{user.pk}:{token}"


class LabImportIntoView(LabAccessMixin, View):
    """The Import dialog of the menu of a lab (write access)."""

    access = Access.WRITE
    template_name = "lab/import_into_modal.html"

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Step 1: pick the file."""
        return self.dialog(request, form=ClabFileForm())

    def dialog(self, request: HttpRequest, status: int = 200, **extra) -> HttpResponse:
        """Render the dialog with ``extra`` (form, preview, token, errors)."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab))
        blocker = ""
        if self.lab.state not in IMPORTABLE:
            state = self.lab.get_state_display().lower()
            blocker = f"{self.lab.name} is {state}: import once the operation in progress ends."
        context = {"lab": self.lab, "blocker": blocker, "running": not self.lab.is_editable}
        response = render(request, self.template_name, {**context, **extra})
        response.status_code = status
        return vary_on_htmx(response)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Step 2 (a file posted): show what it changes. Step 3 (a token): import it."""
        token = request.POST.get("token", "")
        if token:
            return self.confirm(request, token)
        upload = request.FILES.get("file")
        crud = LabCrud(request.user)
        try:
            preview = crud.import_into(self.lab.pk, upload, dry_run=True)
        except Conflict:
            return self.dialog(request, status=422, form=ClabFileForm())
        except Invalid as error:
            return self.dialog(request, status=422, form=error.form)
        if preview.errors:
            form = ClabFileForm(request.POST, request.FILES)
            return self.dialog(request, status=422, form=form, preview=preview)
        token = secrets.token_urlsafe(16)
        upload.seek(0)
        cache.set(_key(self.lab, request.user, token), (upload.name, upload.read()), TOKEN_SECONDS)
        return self.dialog(request, preview=preview, token=token, file_name=upload.name)

    def confirm(self, request: HttpRequest, token: str) -> HttpResponse:
        """Import the file kept under ``token`` into the lab."""
        kept = cache.get(_key(self.lab, request.user, token))
        if kept is None:
            return self.dialog(
                request,
                status=422,
                form=ClabFileForm(),
                expired="The file is no longer kept (15 minutes): pick it again.",
            )
        crud = LabCrud(request.user)
        try:
            outcome = crud.import_into(self.lab.pk, as_upload(*kept))
        except Conflict:
            return self.dialog(request, status=422, form=ClabFileForm())
        except ImportRefused as error:
            preview = crud.import_into(self.lab.pk, as_upload(*kept), dry_run=True)
            preview.errors = error.outcome.errors or preview.errors
            return self.dialog(request, status=422, preview=preview, form=ClabFileForm())
        except Invalid as error:
            message = " ".join(sum(error.form.errors.values(), [])) if error.form else error.message
            return self.dialog(request, status=422, form=ClabFileForm(), expired=message)
        cache.delete(_key(self.lab, request.user, token))
        if outcome.notes:
            messages.warning(request, f"Check the lab: {'; '.join(outcome.notes)}.")
        return done(request, lab_url(self.lab), f"Lab {self.lab.name} updated from the file")
