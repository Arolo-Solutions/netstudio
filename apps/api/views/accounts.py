"""REST endpoints of the teams and the users (administrators), thin over
``actions.accounts``."""

from django.http import HttpRequest, HttpResponse

from apps.api.services.actions import accounts
from apps.api.views.base import ApiView, ok, paginate


class TeamListView(ApiView):
    """``GET`` (paged), ``POST /teams``."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return one page of the teams, by name."""
        return ok(paginate(request, accounts.team_rows(self.caller), accounts.team_row))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create a team."""
        return ok(accounts.create_team(self.caller, self.json()), 201)


class TeamView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /teams/<id>``."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, team_id: int) -> HttpResponse:
        """Return the team with its members and its lab shares."""
        return ok(accounts.get_team(self.caller, team_id))

    def patch(self, request: HttpRequest, team_id: int) -> HttpResponse:
        """Change the fields given."""
        return ok(accounts.update_team(self.caller, team_id, self.json()))

    def delete(self, request: HttpRequest, team_id: int) -> HttpResponse:
        """Delete it with its memberships and its lab shares."""
        return ok(accounts.delete_team(self.caller, team_id))


class UserListView(ApiView):
    """``GET`` (paged), ``POST /users``."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return one page of the accounts, by name."""
        return ok(paginate(request, accounts.user_rows(self.caller), accounts.user_row))

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create a local account; the password is taken, never returned."""
        return ok(accounts.create_user(self.caller, self.json()), 201)


class UserView(ApiView):
    """``GET /users/<id>``."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest, user_id: int) -> HttpResponse:
        """Return the account."""
        return ok(accounts.get_user(self.caller, user_id))


class UserSetView(ApiView):
    """``PUT /users/<id>/role``, ``/password``, ``/active``: one value set to the state given."""

    http_method_names = ["put"]
    #: Which value the path sets.
    field = ""
    ACTIONS = {
        "role": accounts.set_user_role,
        "password": accounts.set_user_password,
        "active": accounts.set_user_active,
    }

    def put(self, request: HttpRequest, user_id: int) -> HttpResponse:
        """Set the value and return the account."""
        return ok(self.ACTIONS[self.field](self.caller, user_id, self.json()))
