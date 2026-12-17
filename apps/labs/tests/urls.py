"""URLs used only by the tests: the real URLs plus a read, a write and an admin view of a lab."""

from django.http import HttpRequest, HttpResponse
from django.urls import include, path
from django.views import View

from apps.core.mixins import LabAccessMixin


class LabProbe(LabAccessMixin, View):
    """Answers with the lab name and the user's access, once the mixin let the request in."""

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return ``name:access``."""
        return HttpResponse(f"{self.lab.name}:{self.lab_access}")

    post = get


handler403 = "apps.core.views.errors.permission_denied"

urlpatterns = [
    path("", include("apps.core.urls")),
    path("", include("apps.accounts.urls")),
    path("test/labs/<int:lab_id>/read/", LabProbe.as_view(access="read")),
    path("test/labs/<int:lab_id>/write/", LabProbe.as_view(access="write")),
    path("test/labs/<int:lab_id>/admin/", LabProbe.as_view(access="admin")),
]
