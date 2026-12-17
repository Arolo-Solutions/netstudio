"""The page URLs of before 2026-11-12: ``/catalog/...`` became ``/templates/...`` and
``/catalog/stacks/...`` became ``/stacks/...``. Bookmarks and links keep working."""

from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.views import View

from apps.core.mixins import LoginRequiredMixin


class MovedView(LoginRequiredMixin, View):
    """Redirect for good to ``prefix`` + the rest of the path, query string kept: 301 for a
    read, 308 for a form post (the method and body are kept). Signed-in users only, like the
    pages it leads to: an anonymous user signs in first and comes back here."""

    prefix = "/"

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Answer every method with the permanent redirect."""
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        target = self.prefix + kwargs.get("rest", "")
        if request.META.get("QUERY_STRING"):
            target += "?" + request.META["QUERY_STRING"]
        response = HttpResponseRedirect(target)
        response.status_code = 301 if request.method in ("GET", "HEAD") else 308
        return response
