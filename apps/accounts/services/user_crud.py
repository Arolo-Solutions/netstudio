"""Users, once, for the Users tab, the REST API and the MCP tools: list, read, create a local
account, set the role, set the password of a local account, deactivate, reactivate.

``UserCrud(user)`` is for administrators, with the guards of the Users tab:

- the values are checked by the forms of the dialogs (``UserCreateForm``, ``UserRoleForm``,
  ``UserPasswordForm``: the password validators of the settings), whatever the caller;
- an administrator does not change their own role, nor deactivate their own account;
- the last active administrator is never demoted nor deactivated;
- the password of an account from the SSO stays with the SSO (409 ``refused``).

A password is taken, never returned nor logged. Each change is logged as the page logs it
(``services.users``, ``services.teams.change_role``); an account is not an operation, so it
does not appear in the Activity.
"""

from collections.abc import Mapping

from apps.accounts.forms import UserCreateForm, UserPasswordForm, UserRoleForm
from apps.accounts.models import User
from apps.accounts.roles import DEFAULT_ROLE, Role
from apps.accounts.services import teams, users
from apps.accounts.services.team_crud import object_id, require_admin
from apps.accounts.services.teams import TeamChangeRefused
from apps.accounts.sso import sso_source
from apps.core.errors import Conflict, NotFound, invalid_form

#: The fields of the New user dialog, as it posts them.
CREATE_FIELDS = ("username", "email", "first_name", "last_name", "role", "password1", "password2")


class UserCrud:
    """What ``user`` may do on the accounts (administrators)."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self) -> list[User]:
        """Return every account as the Users tab lists it: by name, each with ``role``,
        ``owned_lab_count`` and its teams."""
        require_admin(self.user)
        rows = list(teams.users_overview())
        for row in rows:
            row.role = teams.role_of_listed(row)
        return rows

    def get(self, user_id) -> User:
        """Return account ``user_id`` as ``list`` gives it (404 for an unknown id)."""
        require_admin(self.user)
        found = teams.users_overview().filter(pk=object_id(user_id, "user")).first()
        if found is None:
            raise NotFound("No user matches the given id.")
        found.role = teams.role_of_listed(found)
        return found

    def create(self, data: Mapping) -> User:
        """Create a local account, as the New user dialog: ``username``, ``email``,
        ``first_name``, ``last_name``, ``role`` (default lab user), ``password1`` and
        ``password2``. ``Invalid`` carries the bound form."""
        require_admin(self.user)
        values = {"role": DEFAULT_ROLE, **{k: data[k] for k in CREATE_FIELDS if k in data}}
        form = UserCreateForm(values)
        if not form.is_valid():
            raise invalid_form(form, "The user was not created.")
        created = users.create_local_user(self.user, form)
        return self.get(created.pk)

    def _refused(self, refused: TeamChangeRefused) -> Conflict:
        """Return the 409 of a change the Users tab refuses too."""
        return Conflict(str(refused), code="refused")

    def set_role(self, user_id, role) -> User:
        """Give an account the ``role`` of the role select: not one's own, and the last active
        administrator keeps theirs (409 ``refused``). A demoted superuser stops being one."""
        target = self.get(user_id)
        form = UserRoleForm({"role": role if isinstance(role, str) else ""})
        if not form.is_valid():
            raise invalid_form(form, "The role was not changed.")
        try:
            teams.change_role(self.user, target, Role(form.cleaned_data["role"]))
        except TeamChangeRefused as refused:
            raise self._refused(refused) from None
        return self.get(target.pk)

    def password_form(self, target: User, data: Mapping | None = None) -> UserPasswordForm:
        """Return the password form of the user dialog for ``target``."""
        require_admin(self.user)
        return UserPasswordForm(target, data)

    def set_password(self, user_id, data: Mapping) -> User:
        """Set a new password for a local account, as the user dialog: ``new_password1`` and
        ``new_password2``. Refused for an account from the SSO (409 ``refused``). Its sessions
        end; the caller keeps their own (the page does that)."""
        target = self.get(user_id)
        if users.is_sso_account(target):
            raise Conflict(
                f"This account signs in through {sso_source()}: its password is managed there.",
                code="refused",
            )
        form = self.password_form(target, data)
        if not form.is_valid():
            raise invalid_form(form, "The password was not set.")
        try:
            users.reset_password(self.user, target, form)
        except TeamChangeRefused as refused:
            raise self._refused(refused) from None
        return self.get(target.pk)

    def set_active(self, user_id, active: bool) -> User:
        """Deactivate (``active`` false) or reactivate an account. Nothing is deleted; a
        deactivated account cannot sign in and its API tokens stop working. Not one's own
        account, nor the last active administrator (409 ``refused``)."""
        target = self.get(user_id)
        try:
            users.set_active(self.user, target, bool(active))
        except TeamChangeRefused as refused:
            raise self._refused(refused) from None
        return self.get(target.pk)
