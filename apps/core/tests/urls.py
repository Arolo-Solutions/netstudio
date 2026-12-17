"""URLs used only by the tests: the real URLs plus views that fail or add messages."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import include, path
from django.views import View

from apps.accounts.roles import Role
from apps.core.htmx import is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin


def forbidden(request: HttpRequest) -> HttpResponse:
    """Refuse every request, like a permission mixin does."""
    raise PermissionDenied


def crash(request: HttpRequest) -> HttpResponse:
    """Fail with an unhandled exception."""
    raise RuntimeError("boom")


def with_messages(request: HttpRequest) -> HttpResponse:
    """Render the home page with a success and an error message."""
    messages.success(request, "Lab saved")
    messages.error(request, "Start failed")
    return render(request, "shell/home.html")


class AdminPage(RoleRequiredMixin, View):
    """An admin page (administrators only): a fragment for HTMX, the full page otherwise."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page or its fragment."""
        if is_htmx(request):
            return vary_on_htmx(HttpResponse("<p>admin fragment</p>"))
        return vary_on_htmx(render(request, "shell/home.html"))

    def post(self, request: HttpRequest) -> HttpResponse:
        """A write action of the admin page."""
        return HttpResponse("<p>admin posted</p>")


handler403 = "apps.core.views.errors.permission_denied"

urlpatterns = [
    path("", include("apps.core.urls")),
    path("", include("apps.accounts.urls")),
    path("test/forbidden/", forbidden),
    path("test/crash/", crash),
    path("test/messages/", with_messages),
    path("test/admin/", AdminPage.as_view()),
    path("test/lab-users/", AdminPage.as_view(roles=(Role.ADMINISTRATOR, Role.LAB_USER))),
]
