"""Teams, once, for the Teams tab, the REST API and the MCP tools: list, read, create, change
(name, description, members), delete.

``TeamCrud(user)`` is for administrators. The values are checked by ``TeamForm``, the form of
the team dialog, whatever the caller: the API passes its values to the same form, so a value
is refused the same way everywhere. A field left out on a change keeps its value; ``members``
given is the exact member list.

A change is logged as the dialog logs it (``teams.save_team``); a team is not an operation, so
it does not appear in the Activity.
"""

from collections.abc import Mapping

from django.db import transaction

from apps.accounts.forms import TeamForm
from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.accounts.services import teams
from apps.accounts.services.roles import get_role
from apps.core import events
from apps.core.args import form_strings
from apps.core.errors import BadRequest, Forbidden, NotFound, invalid_form

#: The fields of the team dialog; ``members`` is a list of user ids or usernames.
TEAM_FIELDS = ("name", "description", "members")


def is_admin(user) -> bool:
    """Return True for an active administrator (role group or superuser)."""
    if not getattr(user, "is_authenticated", False):
        return False
    return bool(user.is_superuser or get_role(user) == Role.ADMINISTRATOR)


def require_admin(user) -> None:
    """Refuse anyone but an administrator (403 ``admin_only``)."""
    if not is_admin(user):
        raise Forbidden("Only administrators can do this.", code="admin_only")


def object_id(value, what: str) -> int:
    """Return ``value`` as an id (404 for one that is not a number)."""
    try:
        return int(value)
    except TypeError, ValueError:
        raise NotFound(f"No {what} matches the given id.") from None


def member_values(members) -> list[str]:
    """Return ``members`` (user ids or usernames) as the ids the dialog posts. A username that
    names nobody is kept as typed: the form refuses it ("Pick users from the list")."""
    if not isinstance(members, list):
        raise BadRequest("members must be a list of user ids or usernames.")
    values = []
    for member in members:
        if isinstance(member, bool) or not isinstance(member, int | str):
            raise BadRequest("members must be a list of user ids or usernames.")
        if isinstance(member, int) or member.isdigit():
            values.append(str(member))
            continue
        found = User.objects.filter(username=member).values_list("pk", flat=True).first()
        values.append(str(found) if found is not None else member)
    return values


class TeamCrud:
    """What ``user`` may do on the teams (administrators)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self):
        """Return the teams by name, each with ``member_count``, its members and its lab
        shares (the Teams tab)."""
        require_admin(self.user)
        return teams.teams_overview().order_by("name")

    def get(self, team_id) -> Team:
        """Return team ``team_id`` as ``list`` gives it (404 for an unknown id)."""
        require_admin(self.user)
        team = teams.teams_overview().filter(pk=object_id(team_id, "team")).first()
        if team is None:
            raise NotFound("No team matches the given id.")
        return team

    def form(self, data: Mapping | None = None, team: Team | None = None, posted=None) -> TeamForm:
        """Return the team dialog, bound to ``data`` when given (administrators)."""
        require_admin(self.user)
        return TeamForm(data, instance=team, posted=posted)

    def _values(self, data: Mapping) -> dict:
        """Return ``data`` as the dialog posts it: strings, and the member ids."""
        values: dict = form_strings(data, ("name", "description"))
        if "members" in data:
            values["members"] = member_values(data.get("members") or [])
        return values

    def _save(self, form: TeamForm) -> Team:
        """Save a valid ``form`` with its exact member list."""
        if not form.is_valid():
            raise invalid_form(form, "The team was not saved.")
        with transaction.atomic():
            team = teams.save_team(form.save(commit=False), form.cleaned_data["members"])
            if form.added is not None and form.added.is_bound:
                form.added.save(team)
        return self.get(team.pk)

    def create(self, data: Mapping, posted=None) -> Team:
        """Create a team, as the New team dialog: ``name``, ``description``, ``members``.
        ``posted``: all the dialog sent (``TeamForm``). ``Invalid`` carries the bound form."""
        require_admin(self.user)
        return self._save(self.form(self._values(data), posted=posted))

    def update(self, team_id, data: Mapping, posted=None) -> Team:
        """Change a team: a field left out keeps its value; ``members`` is the exact member
        list (a member taken out loses what the team's lab shares gave). ``Invalid`` carries
        the bound form."""
        team = self.get(team_id)
        values = {
            "name": team.name,
            "description": team.description,
            "members": [str(pk) for pk in team.members.values_list("pk", flat=True)],
            **self._values(data),
        }
        return self._save(self.form(values, team, posted))

    def delete(self, team_id) -> dict:
        """Delete a team with its memberships and its lab shares (its members lose the access
        those shares gave them). Returns its name and what went with it."""
        require_admin(self.user)
        pk = object_id(team_id, "team")
        with transaction.atomic():
            team = Team.objects.select_for_update().filter(pk=pk).first()
            if team is None:
                raise NotFound("No team matches the given id.")
            done = {
                "deleted": team.name,
                "members": team.memberships.count(),
                "lab_shares": team.lab_shares.count(),
            }
            events.record("team.deleted", f"Team {team.name}", user=self.user)
            team.delete()
        return done
