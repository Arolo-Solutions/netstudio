"""URLs of the images app: ``/images/``, ``/images/<id>/check``,
``/images/<id>/repull``, ``/images/<id>/push``, ``/images/<id>/platform``,
``/images/<id>/delete``, ``/images/pull``,
``/images/uploads/``, ``/images/registries/``, ``/images/builds/``, ``/images/vendor-files/`` and
``/images/build-sources/``."""

from django.urls import path

from apps.catalog.images import views

app_name = "images"

urlpatterns = [
    path("", views.ImageListView.as_view(), name="list"),
    path("<int:pk>/check", views.ImageCheckView.as_view(), name="check"),
    path("<int:pk>/repull", views.ImageRepullView.as_view(), name="repull"),
    path("<int:pk>/push", views.ImagePushView.as_view(), name="push"),
    path("<int:pk>/delete", views.ImageDeleteView.as_view(), name="delete"),
    path("<int:pk>/platform", views.ImagePlatformView.as_view(), name="platform"),
    path("pull", views.PullView.as_view(), name="pull"),
    path("pull/registry", views.PullRegistryView.as_view(), name="pull_registry"),
    path("pull/repositories", views.PullRepositoriesView.as_view(), name="pull_repositories"),
    path("pull/tags", views.PullTagsView.as_view(), name="pull_tags"),
    path("pull/folder", views.PullFolderView.as_view(), name="pull_folder"),
    path("pull/reference", views.PullReferenceView.as_view(), name="pull_reference"),
    path("<int:pk>/pull-status", views.PullStatusView.as_view(), name="pull_status"),
    path("uploads/", views.UploadView.as_view(), name="upload"),
    path("uploads/<int:pk>", views.UploadDetailView.as_view(), name="upload_detail"),
    path("uploads/<int:pk>/chunk", views.UploadChunkView.as_view(), name="upload_chunk"),
    path("uploads/<int:pk>/status", views.UploadStatusView.as_view(), name="upload_status"),
    path("builds/new", views.BuildView.as_view(), name="build"),
    path("builds/<int:pk>/cancel", views.BuildCancelView.as_view(), name="build_cancel"),
    path("builds/fields", views.BuildFieldsView.as_view(), name="build_fields"),
    path(
        "vendor-files/<int:pk>/delete",
        views.VendorFileDeleteView.as_view(),
        name="vendor_file_delete",
    ),
    path("build-sources/new", views.BuildSourceCreateView.as_view(), name="build_source_new"),
    path(
        "build-sources/<int:pk>/edit",
        views.BuildSourceEditView.as_view(),
        name="build_source_edit",
    ),
    path(
        "build-sources/<int:pk>/delete",
        views.BuildSourceDeleteView.as_view(),
        name="build_source_delete",
    ),
    path(
        "build-sources/<int:pk>/scan",
        views.BuildSourceScanView.as_view(),
        name="build_source_scan",
    ),
    path(
        "build-sources/<int:pk>/refs",
        views.BuildSourceRefsView.as_view(),
        name="build_source_refs",
    ),
    path("registries/new", views.RegistryCreateView.as_view(), name="registry_new"),
    path("registries/test", views.RegistryFormTestView.as_view(), name="registry_form_test"),
    path("registries/<int:pk>/edit", views.RegistryEditView.as_view(), name="registry_edit"),
    path("registries/<int:pk>/delete", views.RegistryDeleteView.as_view(), name="registry_delete"),
    path("registries/<int:pk>/test", views.RegistryTestView.as_view(), name="registry_test"),
]
