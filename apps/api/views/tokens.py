"""API token pages under ``/tokens/``: a user's own tokens, from the user menu.

- ``/tokens/``: the tokens of the user, with New token. Administrators see every token on
  the Teams page (``/teams/?tab=tokens``) and revoke any of them.
- ``/tokens/new``: the dialog (HTMX); a valid POST answers the dialog with the token shown
  once and the command that adds the MCP server to Claude Code; an invalid one 422.
- ``/tokens/<id>/revoke``: confirmation (GET, HTMX), then the revocation (POST) and back to
  the page it came from (``next``: ``admin`` for the Teams page).
"""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.api.forms import ApiTokenForm
from apps.api.services.tokens import TokenRefused, create_token, revoke_token, visible_tokens
from apps.core.htmx import hx_go, is_htmx, vary_on_htmx
from apps.core.mixins import LoginRequiredMixin
from apps.labs.services.access import is_administrator, role_of


def _back(request: HttpRequest) -> str:
    """Return the page to go back to: the Teams page tab for ``next=admin``, else /tokens/."""
    if request.POST.get("next", request.GET.get("next")) == "admin" and is_administrator(
        request.user
    ):
        return reverse("accounts:teams") + "?tab=tokens"
    return reverse("tokens:list")


class _TokenView(LoginRequiredMixin, View):
    """A token page: a signed-in user with a role (an account waiting for one has no API)."""

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Refuse a user without a role (403)."""
        if request.user.is_authenticated and role_of(request.user) is None:
            raise PermissionDenied("Your account has no role yet.")
        return super().dispatch(request, *args, **kwargs)


class TokenListView(_TokenView):
    """The tokens of the signed-in user."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page."""
        tokens = visible_tokens(request.user).filter(user=request.user)
        context = {"tokens": tokens, "mcp_url": request.build_absolute_uri("/mcp")}
        return render(request, "api_token/list.html", context)


class TokenCreateView(_TokenView):
    """The new token dialog."""

    def modal(self, request: HttpRequest, form, status: int = 200, **extra) -> HttpResponse:
        """Render the dialog."""
        context = {"form": form, "mcp_url": request.build_absolute_uri("/mcp"), **extra}
        response = render(request, "api_token/new_modal.html", context, status=status)
        return vary_on_htmx(response)

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the dialog for HTMX; opened directly, the token page."""
        if not is_htmx(request):
            return redirect("tokens:list")
        return self.modal(request, ApiTokenForm(admin=is_administrator(request.user)))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create the token and show it once, or show what is wrong (422)."""
        form = ApiTokenForm(request.POST, admin=is_administrator(request.user))
        if form.is_valid():
            try:
                token, secret = create_token(
                    request.user, form.cleaned_data["name"], form.cleaned_data["scope"], form.days
                )
            except TokenRefused as error:
                form.add_error(None, str(error))
            else:
                if not is_htmx(request):
                    # Shown in the page, never in a message: messages may sit in a cookie.
                    tokens = visible_tokens(request.user).filter(user=request.user)
                    context = {
                        "tokens": tokens,
                        "mcp_url": request.build_absolute_uri("/mcp"),
                        "token": token,
                        "secret": secret,
                    }
                    return render(request, "api_token/list.html", context)
                response = self.modal(request, form, token=token, secret=secret)
                # The list behind the dialog shows the new token at once.
                response["HX-Trigger"] = "tokens-changed"
                return response
        if not is_htmx(request):
            messages.error(request, "The token was not created: check the fields.")
            return redirect("tokens:list")
        return self.modal(request, form, status=422)


class TokenTableView(_TokenView):
    """The table of the token page, reloaded after a new token (``tokens-changed``)."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the table for HTMX; opened directly, the page."""
        if not is_htmx(request):
            return redirect("tokens:list")
        tokens = visible_tokens(request.user).filter(user=request.user)
        return vary_on_htmx(render(request, "api_token/partials/table.html", {"tokens": tokens}))


class TokenRevokeView(_TokenView):
    """Revoke a token: its user, or an administrator for any token."""

    def token(self, request: HttpRequest, pk: int):
        """Return the token ``pk`` the user manages (404 otherwise)."""
        return get_object_or_404(visible_tokens(request.user), pk=pk)

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Render the confirmation for HTMX; opened directly, go back."""
        token = self.token(request, pk)
        if not is_htmx(request):
            return redirect(_back(request))
        context = {
            "token": token,
            "next": request.GET.get("next", ""),
            "own": token.user_id == request.user.pk,
        }
        return vary_on_htmx(render(request, "api_token/revoke_modal.html", context))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Revoke and go back to the list with a message."""
        token = self.token(request, pk)
        if revoke_token(token, request.user):
            messages.success(request, f"Token {token.name} revoked")
        else:
            messages.warning(request, f"Token {token.name} was already revoked")
        url = _back(request)
        return hx_go(request, url)
