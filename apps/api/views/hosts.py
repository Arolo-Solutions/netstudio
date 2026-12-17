"""REST endpoints of host administration (administrators), thin over ``actions.hosts``.

``POST /hosts``, ``PATCH`` and ``DELETE /hosts/<id>`` live with the reads in ``rest.py``; this
module holds the actions and the resources of one host.
"""

from django.http import HttpRequest, HttpResponse

from apps.api.services.actions import hosts as host_actions
from apps.api.views.base import ApiView, ok, paginate


class HostTokenView(ApiView):
    """``POST /hosts/<id>/enrollment-token``: a new enrollment token, shown this once."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Issue the token; the answer holds it, in clear and in the install command."""
        return ok(host_actions.issue_token(self.caller, host_id), 201)


class HostRevokeView(ApiView):
    """``POST /hosts/<id>/revoke``: cut the daemon off."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Revoke its credential and its unused token."""
        return ok(host_actions.revoke(self.caller, host_id))


class HostNetworkListView(ApiView):
    """``GET``, ``POST /hosts/<id>/networks``: the external management networks."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Return the declared networks and the undeclared ones of the inventory."""
        return ok(host_actions.list_networks(self.caller, host_id))

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Declare one."""
        return ok(host_actions.add_network(self.caller, host_id, self.json()), 201)


class HostNetworkView(ApiView):
    """``PATCH``, ``DELETE /hosts/<id>/networks/<network_id>``."""

    http_method_names = ["patch", "delete"]

    def patch(self, request: HttpRequest, host_id: int, network_id: int) -> HttpResponse:
        """Change the fields given."""
        return ok(host_actions.change_network(self.caller, host_id, network_id, self.json()))

    def delete(self, request: HttpRequest, host_id: int, network_id: int) -> HttpResponse:
        """Remove the declaration (409 while labs use it)."""
        return ok(host_actions.remove_network(self.caller, host_id, network_id))


class HostImageListView(ApiView):
    """``GET /hosts/<id>/images`` (paged, ``q``, ``show``) and ``POST`` (push one)."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Return the library compared with the host."""
        rows = host_actions.image_rows(self.caller, host_id, request.GET)
        return ok(paginate(request, rows, host_actions.image_row))

    def post(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Queue the transfer of ``image`` to the host; 202 with the operation."""
        return ok(host_actions.push_image(self.caller, host_id, self.json()), 202)


class HostImageView(ApiView):
    """``DELETE /hosts/<id>/images/<image_id>``: remove it from the host."""

    http_method_names = ["delete"]

    def delete(self, request: HttpRequest, host_id: int, image_id: int) -> HttpResponse:
        """Queue the removal; 202 with the operation."""
        return ok(host_actions.remove_image(self.caller, host_id, image_id), 202)


class HostVolumeListView(ApiView):
    """``GET /hosts/<id>/volumes``: lab volumes and orphans."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Return the Volumes tab."""
        return ok(host_actions.list_volumes(self.caller, host_id))


class HostVolumeView(ApiView):
    """``DELETE /hosts/<id>/volumes/<name>``: remove an orphan volume."""

    http_method_names = ["delete"]

    def delete(self, request: HttpRequest, host_id: int, name: str) -> HttpResponse:
        """Queue the removal; 202 with the operation."""
        return ok(host_actions.remove_volume(self.caller, host_id, name), 202)


class HostCheckListView(ApiView):
    """``GET /hosts/<id>/checks`` (paged, ``status``)."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Return the checks, newest first."""
        rows = host_actions.check_rows(self.caller, host_id, request.GET)
        return ok(paginate(request, rows, host_actions.check_row))


class HostUnmanagedListView(ApiView):
    """``GET /hosts/<id>/unmanaged``: the labs started by hand, grouped."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, host_id: int) -> HttpResponse:
        """Return the groups."""
        return ok(host_actions.list_unmanaged(self.caller, host_id))


class HostUnmanagedReadView(ApiView):
    """``POST /hosts/<id>/unmanaged/<name>/read``: read the lab on the host (202)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int, name: str) -> HttpResponse:
        """Queue the read."""
        return ok(host_actions.read_unmanaged(self.caller, host_id, name), 202)


class HostUnmanagedProposalView(ApiView):
    """``GET /hosts/<id>/unmanaged/<name>/proposal?operation=<id>``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, host_id: int, name: str) -> HttpResponse:
        """Return the proposal of the read."""
        return ok(host_actions.proposal(self.caller, host_id, name, request.GET))


class HostUnmanagedManageView(ApiView):
    """``POST /hosts/<id>/unmanaged/<name>/manage``: create the lab (201)."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest, host_id: int, name: str) -> HttpResponse:
        """Create the draft lab, and stop the lab started by hand with ``restart``."""
        return ok(host_actions.manage_unmanaged(self.caller, host_id, name, self.json()), 201)
