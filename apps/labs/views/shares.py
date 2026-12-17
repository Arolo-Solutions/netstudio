"""Shares of a lab, on its Settings tab (``/labs/<id>/shares/...``).

Only admin access changes the shares: the owner, administrators and users with an admin share,
direct or through a team. HTMX
gets the Shares panel back with a toast; a plain POST goes back to the Settings tab. A user who
removes or lowers their own admin share leaves the panel: the lab list when no access is left,
else the Settings tab reloaded for the access they still have.
"""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.core.errors import Forbidden, Invalid
from apps.core.htmx import hx_close_modal, hx_notify, is_htmx, vary_on_htmx
from apps.core.mixins import LabAccessMixin
from apps.labs.models import LabShare
from apps.labs.services.access import Access, effective_access
from apps.labs.services.crud import LabCrud
from apps.labs.services.labs import can_manage_shares, share_name, share_rows
from apps.labs.services.share_crud import ShareCrud
from apps.labs.views.common import done, lab_url, posted, shares_context

#: Why a user with write access cannot change the shares.
NOT_OWNER = "Only the owner of this lab and users with admin access on it change its shares."

#: Toast tail after a user removed their own last access to the lab.
NO_ACCESS_LEFT = "you no longer have access to this lab"


class NotOwner(PermissionDenied):
    """The user may write the lab but has no admin access on it."""


class _ShareView(LabAccessMixin, View):
    """A change of the shares of the lab: admin access (owner, administrator, admin share)."""

    access = Access.WRITE

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Answer a lack of admin access (``ShareCrud``'s ``Forbidden``) with its own reason, not
        the generic role message of 403."""
        try:
            return super().dispatch(request, *args, **kwargs)
        except NotOwner, Forbidden:
            if not is_htmx(request):
                messages.error(request, NOT_OWNER)
                return redirect(lab_url(self.lab, "settings"))
            context = shares_context(request, self.lab, False)
            response = render(request, "lab/partials/shares.html", context, status=403)
            return hx_notify(vary_on_htmx(response), NOT_OWNER, "error")

    def get(self, request: HttpRequest, lab_id: int, **kwargs) -> HttpResponse:
        """The shares live on the Settings tab."""
        return redirect(lab_url(self.lab, "settings"))

    def respond(
        self,
        request: HttpRequest,
        message: str,
        *,
        status: str = "success",
        toast: bool = True,
        **extra,
    ) -> HttpResponse:
        """Return the Shares panel with a toast for HTMX, else go back to the Settings tab.

        ``toast=False`` for a form error: it shows on its field only.
        """
        # The CRUD wrote through its own copy of the lab (the Everyone access).
        self.lab.refresh_from_db()
        if status == "success" and not can_manage_shares(request.user, self.lab):
            # The user removed or lowered their own admin share: the panel would be stale.
            if effective_access(request.user, self.lab) is None:
                return done(request, reverse("core:home"), f"{message}: {NO_ACCESS_LEFT}")
            return done(request, lab_url(self.lab, "settings"), message)
        if not is_htmx(request):
            (messages.success if status == "success" else messages.error)(request, message)
            return redirect(lab_url(self.lab, "settings"))
        context = shares_context(request, self.lab, True, **extra)
        code = 200 if status == "success" else 422
        response = vary_on_htmx(render(request, "lab/partials/shares.html", context, status=code))
        return hx_notify(response, message, status) if toast else response


class ShareModeView(_ShareView):
    """Who can open the lab: Everyone at one level, or the selected users and teams."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Save the Everyone access; the user and team shares stay."""
        try:
            access = ShareCrud(request.user).set_mode(self.lab.pk, posted(request))
        except Invalid:
            return self.respond(
                request, "Pick Everyone or Selected users and teams.", status="error"
            )
        if access:
            level = LabShare.Access(access).label.lower()
            return self.respond(request, f"Everyone now has {level} access")
        return self.respond(request, "Only the selected users and teams open the lab now")


class ShareAddView(_ShareView):
    """Share the lab with a user or a team."""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Add the share, or come back with the reason it was refused."""
        try:
            share = ShareCrud(request.user).add(self.lab.pk, posted(request))
        except Invalid as error:
            return self.respond(
                request, error.message, status="error", toast=False, share_form=error.form
            )
        return self.respond(request, f"Lab shared with {share_name(share)}")


class ShareAccessView(_ShareView):
    """Change the access given by a share (read-only, read-write or admin)."""

    def post(self, request: HttpRequest, lab_id: int, share_id: int) -> HttpResponse:
        """Save the new access."""
        try:
            share = ShareCrud(request.user).set_access(self.lab.pk, share_id, posted(request))
        except Invalid:
            return self.respond(request, "Pick read-only, read-write or admin.", status="error")
        level = share.get_access_display().lower()
        return self.respond(request, f"{share_name(share)} now has {level} access")


class ShareRemoveView(_ShareView):
    """Remove a share, after a confirmation (GET, HTMX)."""

    def get(self, request: HttpRequest, lab_id: int, share_id: int) -> HttpResponse:
        """Render the confirmation for HTMX; opened directly, the Settings tab."""
        LabCrud(request.user).get(self.lab.pk, Access.ADMIN)
        if not is_htmx(request):
            return redirect(lab_url(self.lab, "settings"))
        share = get_object_or_404(share_rows(self.lab), pk=share_id)
        context = {"lab": self.lab, "share": share, "name": share_name(share)}
        return vary_on_htmx(render(request, "lab/share_remove_modal.html", context))

    def post(self, request: HttpRequest, lab_id: int, share_id: int) -> HttpResponse:
        """Delete the share and close the confirmation."""
        name = ShareCrud(request.user).remove(self.lab.pk, share_id)
        response = self.respond(request, f"Share with {name} removed")
        return hx_close_modal(response) if is_htmx(request) else response
