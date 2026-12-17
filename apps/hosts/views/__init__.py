"""Views of the hosts app, one file per view group."""

from apps.hosts.views.actions import (
    HostAutoUpdateView,
    HostDeleteView,
    HostMaintenanceView,
    HostRefreshView,
    HostRevokeView,
    HostTokenView,
    HostUpgradeView,
)
from apps.hosts.views.create import HostCreateView
from apps.hosts.views.detail import HostDetailView, HostEditView, HostStatusView
from apps.hosts.views.images import HostImagePushView, HostImageRemoveView
from apps.hosts.views.list import HostListView
from apps.hosts.views.manage import HostUnmanagedManageView
from apps.hosts.views.networks import (
    HostNetworkDeleteView,
    HostNetworkEditView,
    HostNetworkNewView,
)
from apps.hosts.views.prune import HostPruneView
from apps.hosts.views.volumes import HostVolumeRemoveView

__all__ = [
    "HostAutoUpdateView",
    "HostUpgradeView",
    "HostCreateView",
    "HostDeleteView",
    "HostDetailView",
    "HostEditView",
    "HostImagePushView",
    "HostImageRemoveView",
    "HostListView",
    "HostMaintenanceView",
    "HostNetworkDeleteView",
    "HostNetworkEditView",
    "HostNetworkNewView",
    "HostPruneView",
    "HostRefreshView",
    "HostRevokeView",
    "HostStatusView",
    "HostTokenView",
    "HostUnmanagedManageView",
    "HostVolumeRemoveView",
]
