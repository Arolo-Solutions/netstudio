"""URLs of the accounts app: sign-in, sign-out, the OIDC flow and the Teams and users page."""

from django.urls import path
from mozilla_django_oidc.views import OIDCAuthenticationCallbackView

from apps.accounts import views
from apps.accounts.views import LoginView, LogoutView, SSOStartView

app_name = "accounts"

urlpatterns = [
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("teams/", views.TeamListView.as_view(), name="teams"),
    path("teams/new", views.TeamCreateView.as_view(), name="team_new"),
    path("teams/<int:pk>/edit", views.TeamEditView.as_view(), name="team_edit"),
    path("teams/<int:pk>/delete", views.TeamDeleteView.as_view(), name="team_delete"),
    path("teams/users/new", views.UserCreateView.as_view(), name="user_new"),
    path("teams/users/<int:pk>/edit", views.UserEditView.as_view(), name="user_edit"),
    path("teams/users/<int:pk>/role", views.UserRoleView.as_view(), name="user_role"),
    path("teams/users/<int:pk>/password", views.UserPasswordView.as_view(), name="user_password"),
    path("teams/users/<int:pk>/active", views.UserActiveView.as_view(), name="user_active"),
    path("account/password", views.OwnPasswordView.as_view(), name="own_password"),
]

# mozilla-django-oidc reverses these names without a namespace; the callback path is the one
# registered at the provider.
oidc_urlpatterns = [
    path("oidc/authenticate/", SSOStartView.as_view(), name="oidc_authentication_init"),
    path(
        "oidc/callback/",
        OIDCAuthenticationCallbackView.as_view(),
        name="oidc_authentication_callback",
    ),
]
