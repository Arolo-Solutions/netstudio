"""Teams and users (administrators): the Teams tab and the Users tab.

Each action calls one method of the service the page calls (``TeamCrud``, ``UserCrud``), so the
checks and the refusals are the same: the forms of the dialogs, one's own role, the last active
administrator, the password of an account from the SSO.

Passwords are write-only: taken by ``create_user`` and ``set_user_password``, never returned
nor logged. One rule belongs to the API alone: a token never sets the password of its own user
(the Change password dialog of the user menu does, with the current password), so a leaked
token cannot lock its owner out.
"""

from apps.accounts.models import Team, User
from apps.accounts.services.team_crud import TEAM_FIELDS, TeamCrud
from apps.accounts.services.user_crud import UserCrud
from apps.accounts.services.users import is_sso_account
from apps.api.services import serialize
from apps.api.services.access import Caller
from apps.api.services.errors import BadRequest, Forbidden
from apps.core.args import form_strings, refuse_unknown

#: The fields of a new local account; ``password`` is write-only.
USER_FIELDS = ("username", "email", "first_name", "last_name", "role", "password")

# Teams.


def team_row(team: Team) -> dict:
    """Return a team as the Teams tab shows it: its members and the labs shared with it."""
    return {
        "id": team.pk,
        "name": team.name,
        "description": team.description,
        "member_count": len(team.members.all()),
        "members": [
            {
                "id": user.pk,
                "username": user.username,
                "name": user.get_full_name() or user.username,
                "is_active": user.is_active,
            }
            for user in team.members.all()
        ],
        "lab_shares": [
            {"lab": {"id": share.lab_id, "name": share.lab.name}, "access": share.access}
            for share in team.lab_shares.all()
        ],
        "created_at": serialize.when(team.created_at),
        "updated_at": serialize.when(team.updated_at),
    }


def team_rows(caller: Caller):
    """Return the teams by name (administrators), to page with ``team_row``."""
    return TeamCrud(caller.user).list()


def get_team(caller: Caller, team_id) -> dict:
    """Return one team (administrators)."""
    return team_row(TeamCrud(caller.user).get(team_id))


def create_team(caller: Caller, data: dict) -> dict:
    """Create a team, as the New team dialog: ``name``, ``description``, ``members`` (user ids
    or usernames)."""
    caller.require_write()
    refuse_unknown(data, TEAM_FIELDS, "A team")
    return team_row(TeamCrud(caller.user).create(data))


def update_team(caller: Caller, team_id, data: dict) -> dict:
    """Change a team: a field left out keeps its value; ``members`` is the exact member list."""
    caller.require_write()
    if not data:
        raise BadRequest(f"Send at least one field among {', '.join(TEAM_FIELDS)}.")
    refuse_unknown(data, TEAM_FIELDS, "A team")
    return team_row(TeamCrud(caller.user).update(team_id, data))


def delete_team(caller: Caller, team_id) -> dict:
    """Delete a team with its memberships and its lab shares."""
    caller.require_write()
    return TeamCrud(caller.user).delete(team_id)


# Users.


def user_row(user: User) -> dict:
    """Return an account as the Users tab shows it. No password, no hash."""
    return {
        "id": user.pk,
        "username": user.username,
        "name": user.get_full_name() or user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "email": user.email or None,
        "role": str(user.role) if getattr(user, "role", None) else None,
        "is_active": user.is_active,
        "sso": is_sso_account(user),
        "owned_labs": getattr(user, "owned_lab_count", None),
        "teams": [{"id": team.pk, "name": team.name} for team in user.teams.all()],
        "date_joined": serialize.when(user.date_joined),
        "last_login": serialize.when(user.last_login),
    }


def user_rows(caller: Caller) -> list[User]:
    """Return every account as the Users tab lists it (administrators), to page."""
    return UserCrud(caller.user).list()


def get_user(caller: Caller, user_id) -> dict:
    """Return one account (administrators)."""
    return user_row(UserCrud(caller.user).get(user_id))


def create_user(caller: Caller, data: dict) -> dict:
    """Create a local account, as the New user dialog: ``username``, ``email``,
    ``first_name``, ``last_name``, ``role`` (default lab user) and ``password``, checked by the
    password validators. The password is never returned."""
    caller.require_write()
    refuse_unknown(data, USER_FIELDS, "A user")
    values = form_strings(data, USER_FIELDS)
    password = values.pop("password", "")
    values.update({"password1": password, "password2": password})
    return user_row(UserCrud(caller.user).create(values))


def set_user_role(caller: Caller, user_id, data: dict) -> dict:
    """Set the role of an account: ``role`` (``administrator``, ``lab_user``, ``viewer``)."""
    caller.require_write()
    refuse_unknown(data, ("role",), "A role change")
    role = data.get("role")
    if not isinstance(role, str):
        raise BadRequest("role must be one of administrator, lab_user, viewer.")
    return user_row(UserCrud(caller.user).set_role(user_id, role))


def set_user_password(caller: Caller, user_id, data: dict) -> dict:
    """Set the password of a local account: ``password``, checked by the password validators.
    Refused for the token's own user (403 ``own_account``) and for an account from the SSO."""
    caller.require_write()
    refuse_unknown(data, ("password",), "A password change")
    password = data.get("password")
    if not isinstance(password, str) or not password:
        raise BadRequest("Send the new password as password.")
    crud = UserCrud(caller.user)
    target = crud.get(user_id)
    if target.pk == caller.user.pk:
        raise Forbidden(
            "A token cannot set the password of its own user: use Change password in the user"
            " menu.",
            code="own_account",
        )
    values = {"new_password1": password, "new_password2": password}
    return user_row(crud.set_password(target.pk, values))


def set_user_active(caller: Caller, user_id, data: dict) -> dict:
    """Deactivate (``active`` false) or reactivate an account; the state given, never a flip."""
    caller.require_write()
    refuse_unknown(data, ("active",), "An account state")
    active = data.get("active")
    if not isinstance(active, bool):
        raise BadRequest("active must be true or false.")
    return user_row(UserCrud(caller.user).set_active(user_id, active))
