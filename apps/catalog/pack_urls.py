"""URLs of the packs (provisioning 2.2): ``/packs/``, ``/packs/<id>/``."""

from django.urls import path

from apps.catalog import views

app_name = "packs"

urlpatterns = [
    path("", views.PackListView.as_view(), name="list"),
    path("new", views.PackCreateView.as_view(), name="new"),
    path("howto", views.PackHowtoView.as_view(), name="howto"),
    path("step-file", views.StepFileView.as_view(), name="step-file"),
    path("steps-check", views.StepsCheckView.as_view(), name="steps-check"),
    path("steps-values", views.StepsValuesView.as_view(), name="steps-values"),
    path("step-args", views.StepArgsView.as_view(), name="step-args"),
    path("step-keep", views.StepKeepView.as_view(), name="step-keep"),
    path("sources/new", views.PackSourceCreateView.as_view(), name="source-new"),
    path("sources/auth-hint", views.PackSourceAuthHintView.as_view(), name="source-auth-hint"),
    path("sources/<int:pk>/", views.PackSourceView.as_view(), name="source"),
    path("sources/<int:pk>/edit", views.PackSourceEditView.as_view(), name="source-edit"),
    path("sources/<int:pk>/refresh", views.PackSourceRefreshView.as_view(), name="source-refresh"),
    path("sources/<int:pk>/delete", views.PackSourceDeleteView.as_view(), name="source-delete"),
    path(
        "sources/<int:pk>/preview",
        views.PackSourcePreviewView.as_view(),
        name="source-preview",
    ),
    path("<int:pk>/read", views.PackReadVersionView.as_view(), name="read-version"),
    path("<int:pk>/move", views.PackMoveToGitView.as_view(), name="move-to-git"),
    path("<int:pk>/", views.PackDetailView.as_view(), name="detail"),
    path("<int:pk>/delete", views.PackDeleteView.as_view(), name="delete"),
    path("<int:pk>/steps-files", views.PackStepsFilesView.as_view(), name="steps-files"),
    path("<int:pk>/files", views.PackFileUploadView.as_view(), name="file-upload"),
    path(
        "<int:pk>/files/<int:file_pk>/delete",
        views.PackFileDeleteView.as_view(),
        name="file-delete",
    ),
    path(
        "<int:pk>/files/<int:file_pk>/download",
        views.PackFileDownloadView.as_view(),
        name="file-download",
    ),
]
