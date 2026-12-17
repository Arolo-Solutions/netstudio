"""URLs of the API token pages, under ``/tokens/``."""

from django.urls import path

from apps.api.views import tokens

app_name = "tokens"

urlpatterns = [
    path("", tokens.TokenListView.as_view(), name="list"),
    path("new", tokens.TokenCreateView.as_view(), name="new"),
    path("table", tokens.TokenTableView.as_view(), name="table"),
    path("<int:pk>/revoke", tokens.TokenRevokeView.as_view(), name="revoke"),
]
