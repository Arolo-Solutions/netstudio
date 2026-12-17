"""MCP tools of the teams and the users (administrators): one REST endpoint of ``/teams`` and
``/users`` each (``apps.api.services.actions.accounts``), so a tool answers what its endpoint
answers.

Creating an account and setting a password are sensitive writes and say so: the password is
taken, never returned, and a token never sets the password of its own user.
"""

from apps.api.mcp.base import Tool, page
from apps.api.services.actions import accounts
from apps.api.views.base import MAX_PAGE_SIZE

TEAM_ID = {"type": "integer", "description": "Team id (list_teams)."}
USER_ID = {"type": "integer", "description": "User id (list_users)."}
PAGING = {
    "page": {"type": "integer", "minimum": 1},
    "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
}
MEMBERS = {
    "type": "array",
    "items": {"type": ["integer", "string"]},
    "description": "The exact member list: user ids or usernames (list_users).",
}
ROLE = {"enum": ["administrator", "lab_user", "viewer"]}


def _without(args: dict, *names: str) -> dict:
    """Return ``args`` without the ``names`` (the ids of the path)."""
    return {key: value for key, value in args.items() if key not in names}


ACCOUNT_TOOLS: tuple[Tool, ...] = (
    Tool(
        "list_teams",
        "List teams",
        "List the teams by name, as the Teams tab: description, members and the labs shared"
        " with each team (lab_shares). Paged. Administrators.",
        PAGING,
        lambda caller, args: page(args, accounts.team_rows(caller), accounts.team_row),
    ),
    Tool(
        "get_team",
        "Get a team",
        "Read one team with its members and its lab shares. Administrators.",
        {"team_id": TEAM_ID},
        lambda caller, args: accounts.get_team(caller, args.get("team_id")),
        required=("team_id",),
    ),
    Tool(
        "add_team",
        "Create a team",
        "Create a team, as the New team dialog: name (unique, case and spaces ignored),"
        " description, members. Labs are shared with a team by add_share. Administrators.",
        {"name": {"type": "string"}, "description": {"type": "string"}, "members": MEMBERS},
        lambda caller, args: accounts.create_team(caller, args),
        required=("name",),
        writes=True,
    ),
    Tool(
        "set_team",
        "Change a team",
        "Change a team: only the fields given change; members given is the exact member list,"
        " and a member taken out loses the access the team's lab shares gave them."
        " Administrators.",
        {
            "team_id": TEAM_ID,
            "name": {"type": "string"},
            "description": {"type": "string"},
            "members": MEMBERS,
        },
        lambda caller, args: accounts.update_team(
            caller, args.get("team_id"), _without(args, "team_id")
        ),
        required=("team_id",),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "delete_team",
        "Delete a team",
        "Delete a team with its memberships and its lab shares: its members lose the access"
        " those shares gave them. Administrators. Destructive, cannot be undone.",
        {"team_id": TEAM_ID},
        lambda caller, args: accounts.delete_team(caller, args.get("team_id")),
        required=("team_id",),
        writes=True,
        destructive=True,
    ),
    Tool(
        "list_users",
        "List users",
        "List the accounts by name, as the Users tab: role, active or not, sso (signs in"
        " through the SSO), owned labs and teams. No password. Paged. Administrators.",
        PAGING,
        lambda caller, args: page(args, accounts.user_rows(caller), accounts.user_row),
    ),
    Tool(
        "get_user",
        "Get a user",
        "Read one account, as list_users gives it. Administrators.",
        {"user_id": USER_ID},
        lambda caller, args: accounts.get_user(caller, args.get("user_id")),
        required=("user_id",),
    ),
    Tool(
        "add_user",
        "Create a local user",
        "Sensitive write: create a local account that can sign in with a password, as the New"
        " user dialog: username, email (unique), first and last name, role (default lab_user)"
        " and password (at least 8 characters, not common, not only digits, not close to the"
        " name). The password is write-only: never returned nor logged. Administrators.",
        {
            "username": {"type": "string"},
            "email": {"type": "string"},
            "first_name": {"type": "string"},
            "last_name": {"type": "string"},
            "role": ROLE,
            "password": {"type": "string", "description": "Write-only, never returned."},
        },
        lambda caller, args: accounts.create_user(caller, args),
        required=("username", "password"),
        writes=True,
    ),
    Tool(
        "set_user_role",
        "Set the role of a user",
        "Set the role of an account, as the role select of the Users tab: administrator gives"
        " every right. Refused (refused) for one's own role and for the last active"
        " administrator; a demoted superuser stops being one. Administrators.",
        {"user_id": USER_ID, "role": ROLE},
        lambda caller, args: accounts.set_user_role(
            caller, args.get("user_id"), _without(args, "user_id")
        ),
        required=("user_id", "role"),
        writes=True,
        idempotent=True,
    ),
    Tool(
        "set_user_password",
        "Set the password of a user",
        "Sensitive write: replace the password of a local account, as the user dialog; its"
        " other sessions end. The password is write-only: never returned nor logged. Refused"
        " for an account that signs in through the SSO (refused) and for the token's own user"
        " (own_account: use Change password in the user menu). Administrators. Destructive:"
        " the old password stops working.",
        {"user_id": USER_ID, "password": {"type": "string"}},
        lambda caller, args: accounts.set_user_password(
            caller, args.get("user_id"), _without(args, "user_id")
        ),
        required=("user_id", "password"),
        writes=True,
        destructive=True,
    ),
    Tool(
        "deactivate_user",
        "Deactivate a user",
        "Deactivate an account: it cannot sign in, its sessions end and its API tokens stop"
        " working; its labs, shares and tokens are kept. Refused (refused) for one's own"
        " account and the last active administrator. Administrators. Destructive: undo with"
        " reactivate_user.",
        {"user_id": USER_ID},
        lambda caller, args: accounts.set_user_active(
            caller, args.get("user_id"), {"active": False}
        ),
        required=("user_id",),
        writes=True,
        destructive=True,
        idempotent=True,
    ),
    Tool(
        "reactivate_user",
        "Reactivate a user",
        "Reactivate an account: it can sign in again and its API tokens work again until they"
        " expire. Administrators.",
        {"user_id": USER_ID},
        lambda caller, args: accounts.set_user_active(
            caller, args.get("user_id"), {"active": True}
        ),
        required=("user_id",),
        writes=True,
        idempotent=True,
    ),
)
