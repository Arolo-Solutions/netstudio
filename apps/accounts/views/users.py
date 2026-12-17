"""Local accounts: the New user and user dialogs of the Users tab (administrators), and the
Change password dialog of the user menu (any signed-in local account).

Same pattern as the team dialogs (``views/teams.py``): the dialogs load into
``#modal-container``; a successful HTMX POST answers with the Users tab out of band plus
``close-modal`` and ``notify``; an invalid form comes back with status 422. Without htmx the
same URLs render a full page and redirect to the Users tab after a POST.
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.views import View

from apps.accounts.forms import OwnPasswordForm, UserCreateForm, UserPasswordForm
from apps.accounts.models import User
from apps.accounts.services import teams as team_service
from apps.accounts.services import users as service
from apps.accounts.services.user_crud import UserCrud
from apps.accounts.sso import sso_enabled
from apps.accounts.views.teams import _page_url, users_context
from apps.core import events
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_swap, is_htmx, vary_on_htmx
from apps.core.mixins import LoginRequiredMixin, RoleRequiredMixin


def _done(request: HttpRequest, message: str, status: str = "success") -> HttpResponse:
    """Answer a POST of the Users tab: refreshed tab and toast (htmx), or redirect."""
    if not is_htmx(request):
        (messages.success if status == "success" else messages.error)(request, message)
        return redirect(_page_url("users"))
    response = render(request, "user/partials/oob_users.html", users_context(request))
    return end_with_swap(response, message, status)


class UserCreateView(RoleRequiredMixin, View):
    """New user: a local account with its role and password."""

    def _render(self, request: HttpRequest, form: UserCreateForm, status: int = 200):
        """Render the dialog (htmx) or the page."""
        template = "user/create_modal.html" if is_htmx(request) else "user/create.html"
        return vary_on_htmx(render(request, template, {"form": form}, status=status))

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form."""
        return self._render(request, UserCreateForm())

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create the account, or show the errors."""
        try:
            user = UserCrud(request.user).create(request.POST)
        except Invalid as error:
            return self._render(request, error.form, status=422)
        return _done(request, f"User {user.get_username()} created")


def _edit_context(request: HttpRequest, user: User, **forms) -> dict:
    """Context of the user dialog: the account, its password form and what may change."""
    listed = team_service.users_overview().get(pk=user.pk)
    listed.role = team_service.role_of_listed(listed)
    sso = service.is_sso_account(user)
    deactivate_refusal = ""
    if user.pk == request.user.pk:
        deactivate_refusal = "You cannot deactivate your own account."
    elif user.is_active and service.is_last_active_administrator(user):
        deactivate_refusal = "This is the last active administrator."
    return {
        "u": listed,
        "me": request.user,
        "sso": sso,
        "password_form": forms.get("password_form") or (None if sso else UserPasswordForm(user)),
        "deactivate_refusal": deactivate_refusal,
        "sso_enabled": sso_enabled(),
    }


def _edit_response(request: HttpRequest, context: dict, status: int = 200) -> HttpResponse:
    """Render the user dialog (htmx) or the user page."""
    template = "user/edit_modal.html" if is_htmx(request) else "user/edit.html"
    return vary_on_htmx(render(request, template, context, status=status))


class UserEditView(RoleRequiredMixin, View):
    """The user dialog: a new password for a local account, deactivate or reactivate."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the dialog."""
        user = get_object_or_404(User, pk=pk)
        return _edit_response(request, _edit_context(request, user))


class UserPasswordView(RoleRequiredMixin, View):
    """Set a new password for a local account."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """The form is in the user dialog."""
        return redirect("accounts:user_edit", pk=pk)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save the password, or show the errors in the dialog."""
        user = get_object_or_404(User, pk=pk)
        try:
            changed = UserCrud(request.user).set_password(pk, request.POST)
        except Conflict as refused:
            return _done(request, refused.message, "error")
        except Invalid as error:
            context = _edit_context(request, user, password_form=error.form)
            return _edit_response(request, context, status=422)
        if user.pk == request.user.pk:
            # Keep the administrator signed in: a new password ends the other sessions only.
            update_session_auth_hash(request, changed)
        return _done(request, f"New password set for {team_service.display_name(user)}")


class UserActiveView(RoleRequiredMixin, View):
    """Deactivate or reactivate an account (``active`` = ``0`` or ``1``)."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """The buttons are in the user dialog."""
        return redirect("accounts:user_edit", pk=pk)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Apply the change; the Users tab comes back with a toast."""
        user = get_object_or_404(User, pk=pk)
        active = request.POST.get("active") == "1"
        try:
            UserCrud(request.user).set_active(pk, active)
        except Conflict as refused:
            return _done(request, refused.message, "error")
        name = team_service.display_name(user)
        return _done(request, f"{name} {'reactivated' if active else 'deactivated'}")


class OwnPasswordView(LoginRequiredMixin, View):
    """Change password (user menu): the signed-in user sets a new password for themselves.

    An account from the SSO gets the dialog with the reason and no form.
    """

    def _render(self, request: HttpRequest, form, status: int = 200) -> HttpResponse:
        """Render the dialog (htmx) or the page."""
        context = {"form": form, "sso": service.is_sso_account(request.user)}
        template = "user/password_modal.html" if is_htmx(request) else "user/password.html"
        return vary_on_htmx(render(request, template, context, status=status))

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the form."""
        return self._render(request, OwnPasswordForm(request.user))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the new password and keep the session, or show the errors."""
        if service.is_sso_account(request.user):
            return self._render(request, None, status=403)
        form = OwnPasswordForm(request.user, request.POST)
        if not form.is_valid():
            return self._render(request, form, status=422)
        form.save()
        name = form.user.get_username()
        events.record("user.password_set", f"User {name}", user=form.user)
        update_session_auth_hash(request, form.user)
        message = "Password changed"
        if not is_htmx(request):
            messages.success(request, message)
            return redirect(resolve_url(settings.LOGIN_REDIRECT_URL))
        return end_with_swap(HttpResponse(""), message, modal_id="password-modal")
