"""REST endpoints of the Git link of a lab, thin over ``actions.git``: read it (read access),
link, change, test, new key, accept the server key, unlink (write access)."""

from django.http import HttpRequest, HttpResponse

from apps.api.services.actions import git
from apps.api.views.base import ApiView, ok


class GitLinkView(ApiView):
    """``GET``, ``POST``, ``PATCH``, ``DELETE /labs/<id>/git/link``."""

    http_method_names = ["get", "post", "patch", "delete"]

    def get(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Return the link, without any secret."""
        return ok(git.get_link(self.caller, lab_id))

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Link a repository; the HTTPS token is taken, never returned."""
        return ok(git.add_link(self.caller, lab_id, self.json()), 201)

    def patch(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Change the fields given."""
        return ok(git.change_link(self.caller, lab_id, self.json()))

    def delete(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Unlink: the saved configurations and the repository stay."""
        return ok(git.remove_link(self.caller, lab_id))


class GitLinkActionView(ApiView):
    """``POST /labs/<id>/git/test``, ``/git/key`` and ``/git/host-key/accept``."""

    http_method_names = ["post"]
    action = ""

    def post(self, request: HttpRequest, lab_id: int) -> HttpResponse:
        """Run the action."""
        if self.action == "test":
            return ok(git.test_link(self.caller, lab_id))
        if self.action == "key":
            return ok(git.new_key(self.caller, lab_id))
        return ok(git.accept_host_key(self.caller, lab_id, self.json()))
