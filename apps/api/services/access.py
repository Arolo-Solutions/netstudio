"""Who calls the API and what they may reach.

A call acts as the user of its token, with that user's role and lab shares: the same rules
as the UI (``labs.services.access``), plus the scope of the token. Every object a call names
is looked up through these helpers, never with a bare ``get()``:

- a lab without access is a 404 (a lab is not revealed), too low an access a 403 that names
  the cause, as ``LabAccessMixin`` does;
- a node, link, rule, share or configuration version is looked up inside its lab;
- administrator-only calls (hosts in detail, image pulls, host maintenance and prune, every
  token) check the role.

``Caller.require_write`` is called by every action that changes something, so a ``read`` token
is refused whatever the path (REST method or MCP tool).
"""

from dataclasses import dataclass

from apps.api.models import ApiToken
from apps.api.services.errors import Forbidden
from apps.labs.models import Lab
from apps.labs.services.access import (
    Access,
    is_administrator,
    require_creator,
    role_of,
)
from apps.labs.services.access import lab_for as access_lab_for

#: Message of a write refused because of the token scope.
READ_SCOPE = "This API token is read-only: create a token with the write scope to change things."


@dataclass(frozen=True)
class Caller:
    """The user of a call and the token it came with."""

    user: object
    token: ApiToken

    @property
    def is_admin(self) -> bool:
        """True for an administrator (or a superuser)."""
        return is_administrator(self.user)

    @property
    def role(self) -> str | None:
        """The role of the user."""
        return role_of(self.user)

    def require_write(self) -> None:
        """Refuse a change with a ``read`` token (403 ``read_only_token``)."""
        if not self.token.can_write:
            raise Forbidden(READ_SCOPE, code="read_only_token")

    def require_admin(self) -> None:
        """Refuse anyone but an administrator (403)."""
        if not self.is_admin:
            raise Forbidden("Only administrators can do this.", code="admin_only")

    def require_creator(self) -> None:
        """Refuse a role that cannot create labs (viewers, 403)."""
        require_creator(self.user)


def lab_for(caller: Caller, lab_id, needed: str = Access.READ) -> Lab:
    """Return lab ``lab_id`` when ``caller`` has ``needed`` access on it.

    The rules are those of ``labs.services.access.lab_for`` (404 without access, 403 with the
    cause), the same as the UI.
    """
    return access_lab_for(caller.user, lab_id, needed)
