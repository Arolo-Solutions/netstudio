"""Apply now: the confirmation dialog and the answers of the lab page.

``/labs/<id>/forwards/apply``: GET is the dialog for HTMX (``#modal-container``), opened from
the Access tab, the node panel of the map and the studio; it lists everything the redeploy
loses (``apply_now_preview``). POST queues the redeploy (``redeploy_lab``) and loads the lab
page on the tab it came from (``next``: Access by default, or the map), which shows its
progress; a refusal comes back in the dialog (status 422). Opened
directly, the dialog goes to the Access tab.

``/labs/<id>/forwards/apply/continue`` and ``.../cancel`` (POST) answer a redeploy waiting for
the user after a failed extraction: go on without those configurations, or cancel (nothing
destroyed). Write access for all of them.
"""

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views import View

from apps.core.errors import Conflict
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.services.access import Access
from apps.labs.services.apply_now import apply_now_preview
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.labs.views.common import done, lab_url, posted
from apps.labs.views.forwards import next_tab
from apps.labs.views.lifecycle import _LabActionView
from apps.operations.models import Operation


class ApplyNowView(LabAccessMixin, View):
    """The Apply now dialog and the redeploy itself (write access)."""

    access = Access.WRITE

    def render_dialog(self, request: HttpRequest, error: str = "", status: int = 200):
        """Render the dialog with what the redeploy loses."""
        context = {
            "lab": self.lab,
            "preview": apply_now_preview(self.lab),
            "error": error,
            "next": next_tab(request),
        }
        return vary_on_htmx(render(request, "lab/apply_modal.html", context, status=status))

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Render the dialog for HTMX, else go to the Access tab."""
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "access"))
        return self.render_dialog(request)

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Queue the redeploy, with the extraction when it stays checked."""
        data = posted(request, flags=("extract_configs",))
        try:
            LabLifecycle(request.user).apply(self.lab.pk, data)
        except Conflict as exc:
            if is_htmx(request):
                return self.render_dialog(request, str(exc), status=422)
            messages.error(request, str(exc))
            return redirect(lab_url(self.lab, "access"))
        url = lab_url(self.lab, next_tab(request))
        return done(request, url, f"Redeploy of {self.lab.name} requested")


class ApplyContinueView(_LabActionView):
    """Go on with the waiting redeploy, stop or pause without the configurations that failed."""

    def act(self, request: HttpRequest) -> str:
        """Create the jobs that follow the extraction."""
        operation = LabLifecycle(request.user).continue_without_configs(self.lab.pk)
        if operation.kind == Operation.Kind.LAB_REDEPLOY:
            return f"Redeploy of {self.lab.name} goes on"
        return (
            f"{operation.get_kind_display()} of {self.lab.name} goes on without the configurations"
        )


class ApplyCancelView(_LabActionView):
    """Cancel the waiting redeploy, stop or pause: the lab keeps running."""

    def act(self, request: HttpRequest) -> str:
        """Cancel the operation."""
        operation = LabLifecycle(request.user).cancel_after_extraction(self.lab.pk)
        if operation.kind == Operation.Kind.LAB_REDEPLOY:
            return f"Redeploy of {self.lab.name} cancelled: nothing was stopped"
        return f"{operation.get_kind_display()} of {self.lab.name} cancelled: the lab keeps running"
