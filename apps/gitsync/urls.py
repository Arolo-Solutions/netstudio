"""URLs of the gitsync app, under ``/labs/<id>/git/``."""

from django.urls import path

from apps.gitsync import views

app_name = "gitsync"

urlpatterns = [
    path("", views.GitLinkView.as_view(), name="link"),
    path("test", views.GitTestView.as_view(), name="test"),
    path("key", views.GitKeyView.as_view(), name="key"),
    path("host-key/accept", views.GitHostKeyAcceptView.as_view(), name="host-key-accept"),
    path("unlink", views.GitUnlinkView.as_view(), name="unlink"),
    path("status", views.GitStatusView.as_view(), name="status"),
    path("commit", views.GitCommitView.as_view(), name="commit"),
    path("push", views.GitPushView.as_view(), name="push"),
    path("pull", views.GitPullView.as_view(), name="pull"),
]
