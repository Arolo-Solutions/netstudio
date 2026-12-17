"""Sign-in and sign-out.

The sign-in page offers the SSO button when OIDC is configured (``OIDC_ENABLED``) and always a
username and password form checked by ``ModelBackend``: dev slots other than 0 have no OIDC
callback. These views are public on purpose: they are how a user gets a
session, so they carry no access mixin.
"""

from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib.auth import login, logout
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render, resolve_url
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from mozilla_django_oidc.views import OIDCAuthenticationRequestView

from apps.accounts.forms import LoginForm
from apps.accounts.sso import sso_name
from apps.core.edition import call
from apps.core.mixins import LabAccessMixin, RoleRequiredMixin, user_has_role
from apps.labs.models import Lab
from apps.labs.services.access import effective_access

_TEMPLATE = "user/login.html"


def _can_open(user, url: str) -> bool:
    """Return False when ``user`` would get a 403 or a 404 on the page at ``url``.

    The admin pages need their role, a lab page needs an access to the lab. A ``next`` left by
    another user's session (sign-out, then Back) must not land the new user on a refusal.
    """
    try:
        match = resolve(urlsplit(url).path)
    except Resolver404:
        return True
    view_class = getattr(match.func, "view_class", None)
    if view_class is None:
        return True
    if issubclass(view_class, RoleRequiredMixin):
        roles = match.func.view_initkwargs.get("roles", view_class.roles)
        return user_has_role(user, roles)
    if issubclass(view_class, LabAccessMixin):
        lab = Lab.objects.filter(pk=match.kwargs.get(view_class.lab_url_kwarg)).first()
        return lab is not None and effective_access(user, lab) is not None
    return True


def next_url(request: HttpRequest, candidate: str) -> str:
    """Return ``candidate`` when it is a safe URL, or the default page after sign-in.

    The default page too when the signed-in user cannot open ``candidate`` (``_can_open``).
    """
    if url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ) and (not request.user.is_authenticated or _can_open(request.user, candidate)):
        return candidate
    return resolve_url(settings.LOGIN_REDIRECT_URL)


def _next_url(request: HttpRequest) -> str:
    """Return the page to open after the sign-in, from the ``next`` of the request."""
    return next_url(request, request.POST.get("next") or request.GET.get("next") or "")


class LoginView(View):
    """The sign-in page: SSO button and local account form."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the page, or go on if the user is already signed in."""
        if request.user.is_authenticated:
            return redirect(_next_url(request))
        return self._render(request, LoginForm(request))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Check the username and password, then sign in."""
        form = LoginForm(request, data=request.POST)
        if not form.is_valid():
            return self._render(request, form, status=422)
        login(request, form.get_user())
        return redirect(_next_url(request))

    @staticmethod
    def _render(request: HttpRequest, form: LoginForm, status: int = 200) -> HttpResponse:
        """Render the page with ``form``."""
        wanted = request.POST.get("next") or request.GET.get("next") or ""
        sso_url = ""
        if settings.OIDC_ENABLED:
            sso_url = reverse("oidc_authentication_init")
            if wanted:
                sso_url += "?" + urlencode({"next": wanted})
        links = [(sso_name(), sso_url)] if sso_url else []
        links += call(settings.EDITION.sign_in_links, request, wanted, default=[])
        context = {"form": form, "next": wanted, "links": links}
        return render(request, _TEMPLATE, context, status=status)


class LogoutView(View):
    """Sign out (POST only, so a link or an image cannot sign a user out)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> HttpResponse:
        """End the session and go back to the sign-in page."""
        logout(request)
        return redirect(settings.LOGOUT_REDIRECT_URL)


class SSOStartView(OIDCAuthenticationRequestView):
    """Start of the OIDC flow; 404 when OIDC is not configured."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Redirect to the provider."""
        if not settings.OIDC_ENABLED:
            raise Http404("SSO is not configured")
        return super().get(request)
