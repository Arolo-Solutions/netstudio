"""Views of the accounts app, one file per view group."""

from apps.accounts.views.auth import LoginView, LogoutView, SSOStartView
from apps.accounts.views.teams import (
    TeamCreateView,
    TeamDeleteView,
    TeamEditView,
    TeamListView,
    UserRoleView,
)
from apps.accounts.views.users import (
    OwnPasswordView,
    UserActiveView,
    UserCreateView,
    UserEditView,
    UserPasswordView,
)

__all__ = [
    "LoginView",
    "LogoutView",
    "OwnPasswordView",
    "SSOStartView",
    "TeamCreateView",
    "TeamDeleteView",
    "TeamEditView",
    "TeamListView",
    "UserActiveView",
    "UserCreateView",
    "UserEditView",
    "UserPasswordView",
    "UserRoleView",
]
