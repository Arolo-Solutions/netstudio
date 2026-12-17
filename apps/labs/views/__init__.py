"""Views of the labs app, one file per view group."""

from apps.labs.views.api import (
    ClabPreviewView,
    MapDataView,
    MapLayoutView,
    MapStateView,
    TopologySaveView,
    TopologyValidateView,
)
from apps.labs.views.apply import ApplyCancelView, ApplyContinueView, ApplyNowView
from apps.labs.views.configs import (
    ConfigAsciiCopyView,
    ConfigDeleteView,
    ConfigDiffView,
    ConfigDownloadView,
    ConfigEditView,
    ConfigPinView,
    ConfigResetView,
    ConfigStartupView,
    ConfigUploadView,
    ConfigVersionView,
    ConfigZipView,
)
from apps.labs.views.create import LabCreateView, LabImportView
from apps.labs.views.detail import (
    LabClabYamlView,
    LabDetailView,
    LabExportView,
    LabNetworkView,
    LabSettingsView,
)
from apps.labs.views.forwards import (
    ForwardAddView,
    ForwardDiscardAllView,
    ForwardDiscardView,
    ForwardHintView,
    ForwardRemoveView,
    ForwardWebView,
)
from apps.labs.views.import_into import LabImportIntoView
from apps.labs.views.lifecycle import (
    LabExtractView,
    LabForceStopView,
    LabForgetKeptView,
    LabLiveView,
    LabOperationView,
    LabPacksView,
    LabPackVersionView,
    LabPauseView,
    LabProvisionSettingsView,
    LabProvisionView,
    LabRefreshView,
    LabResetInstanceView,
    LabRestartNodeView,
    LabResumeView,
    LabStartNodeView,
    LabStopNodeView,
    LabStopView,
)
from apps.labs.views.list import LabListView
from apps.labs.views.manage import (
    LabDeleteView,
    LabDuplicateView,
    VolumeClearView,
)
from apps.labs.views.map import MapLegendView, MapPanelView
from apps.labs.views.node_login import NodeLoginView
from apps.labs.views.nodes_action import LabNodesActionView, LabNodesRunView
from apps.labs.views.reads import LabLogsView, LabVolumeDownloadView, LabVolumeView
from apps.labs.views.shares import (
    ShareAccessView,
    ShareAddView,
    ShareModeView,
    ShareRemoveView,
)
from apps.labs.views.ssh_config import LabSshConfigView
from apps.labs.views.stack_login import StackLoginView
from apps.labs.views.start import LabStartCheckView, LabStartView
from apps.labs.views.studio import LabStudioView, StudioPacksView

__all__ = [
    "LabLogsView",
    "LabVolumeDownloadView",
    "LabVolumeView",
    "ApplyCancelView",
    "ApplyContinueView",
    "ApplyNowView",
    "ClabPreviewView",
    "ConfigAsciiCopyView",
    "ConfigDeleteView",
    "ConfigDiffView",
    "ConfigDownloadView",
    "ConfigPinView",
    "ConfigResetView",
    "ConfigStartupView",
    "ConfigEditView",
    "ConfigUploadView",
    "ConfigVersionView",
    "ConfigZipView",
    "ForwardAddView",
    "ForwardHintView",
    "ForwardDiscardAllView",
    "ForwardDiscardView",
    "ForwardRemoveView",
    "ForwardWebView",
    "LabSshConfigView",
    "LabClabYamlView",
    "LabCreateView",
    "LabDeleteView",
    "LabDetailView",
    "LabDuplicateView",
    "LabExportView",
    "LabForceStopView",
    "LabImportIntoView",
    "LabImportView",
    "LabListView",
    "LabLiveView",
    "LabNetworkView",
    "LabOperationView",
    "LabPauseView",
    "LabPacksView",
    "LabPackVersionView",
    "LabProvisionSettingsView",
    "LabProvisionView",
    "LabRefreshView",
    "LabForgetKeptView",
    "LabResetInstanceView",
    "LabExtractView",
    "LabRestartNodeView",
    "LabStartNodeView",
    "LabStopNodeView",
    "LabNodesActionView",
    "LabNodesRunView",
    "LabResumeView",
    "LabSettingsView",
    "LabStartCheckView",
    "LabStartView",
    "LabStopView",
    "LabStudioView",
    "MapDataView",
    "MapLayoutView",
    "MapLegendView",
    "MapPanelView",
    "NodeLoginView",
    "StackLoginView",
    "MapStateView",
    "ShareAccessView",
    "ShareAddView",
    "ShareModeView",
    "ShareRemoveView",
    "StudioPacksView",
    "TopologySaveView",
    "TopologyValidateView",
    "VolumeClearView",
]
