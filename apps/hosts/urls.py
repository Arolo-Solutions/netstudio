"""URLs of the hosts app."""

from django.urls import path

from apps.hosts import views

app_name = "hosts"

urlpatterns = [
    path("", views.HostListView.as_view(), name="list"),
    path("new", views.HostCreateView.as_view(), name="new"),
    path("<int:pk>/", views.HostDetailView.as_view(), name="detail"),
    path("<int:pk>/status", views.HostStatusView.as_view(), name="status"),
    path("<int:pk>/edit", views.HostEditView.as_view(), name="edit"),
    path("<int:pk>/token", views.HostTokenView.as_view(), name="token"),
    path("<int:pk>/refresh", views.HostRefreshView.as_view(), name="refresh"),
    path("<int:pk>/revoke", views.HostRevokeView.as_view(), name="revoke"),
    path("<int:pk>/maintenance", views.HostMaintenanceView.as_view(), name="maintenance"),
    path("<int:pk>/upgrade", views.HostUpgradeView.as_view(), name="upgrade"),
    path("<int:pk>/auto-update", views.HostAutoUpdateView.as_view(), name="auto-update"),
    path("<int:pk>/delete", views.HostDeleteView.as_view(), name="delete"),
    path("<int:pk>/prune", views.HostPruneView.as_view(), name="prune"),
    path("<int:pk>/networks/new", views.HostNetworkNewView.as_view(), name="network-new"),
    path(
        "<int:pk>/networks/<int:network_pk>/edit",
        views.HostNetworkEditView.as_view(),
        name="network-edit",
    ),
    path(
        "<int:pk>/networks/<int:network_pk>/delete",
        views.HostNetworkDeleteView.as_view(),
        name="network-delete",
    ),
    path(
        "<int:pk>/images/<int:image_pk>/push",
        views.HostImagePushView.as_view(),
        name="image-push",
    ),
    path(
        "<int:pk>/images/<int:image_pk>/remove",
        views.HostImageRemoveView.as_view(),
        name="image-remove",
    ),
    path(
        "<int:pk>/unmanaged/<str:name>/manage",
        views.HostUnmanagedManageView.as_view(),
        name="unmanaged_manage",
    ),
    path(
        "<int:pk>/volumes/<str:name>/remove",
        views.HostVolumeRemoveView.as_view(),
        name="volume-remove",
    ),
]
