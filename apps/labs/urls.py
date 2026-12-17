"""URLs of the labs app. The lab list is the home page, ``core:home``."""

from django.urls import path

from apps.labs import views

app_name = "labs"

urlpatterns = [
    path("new", views.LabCreateView.as_view(), name="new"),
    path("import", views.LabImportView.as_view(), name="import"),
    path("<int:lab_id>/", views.LabDetailView.as_view(), name="detail"),
    path("<int:lab_id>/clab.yml", views.LabClabYamlView.as_view(), name="clab-yaml"),
    path("<int:lab_id>/export.zip", views.LabExportView.as_view(), name="export"),
    path("<int:lab_id>/settings", views.LabSettingsView.as_view(), name="settings"),
    path("<int:lab_id>/network", views.LabNetworkView.as_view(), name="network"),
    path("<int:lab_id>/start", views.LabStartView.as_view(), name="start"),
    path("<int:lab_id>/start/check", views.LabStartCheckView.as_view(), name="start-check"),
    path("<int:lab_id>/stop", views.LabStopView.as_view(), name="stop"),
    path("<int:lab_id>/pause", views.LabPauseView.as_view(), name="pause"),
    path("<int:lab_id>/resume", views.LabResumeView.as_view(), name="resume"),
    path("<int:lab_id>/refresh", views.LabRefreshView.as_view(), name="refresh"),
    path("<int:lab_id>/provision", views.LabProvisionView.as_view(), name="provision"),
    path(
        "<int:lab_id>/provision/reset",
        views.LabResetInstanceView.as_view(),
        name="provision-reset",
    ),
    path(
        "<int:lab_id>/provision/forget",
        views.LabForgetKeptView.as_view(),
        name="provision-forget",
    ),
    path(
        "<int:lab_id>/provision/settings",
        views.LabProvisionSettingsView.as_view(),
        name="provision-settings",
    ),
    path("<int:lab_id>/packs", views.LabPacksView.as_view(), name="packs"),
    path("<int:lab_id>/packs/version", views.LabPackVersionView.as_view(), name="pack-version"),
    path("<int:lab_id>/studio/packs", views.StudioPacksView.as_view(), name="studio-packs"),
    path("<int:lab_id>/logs", views.LabLogsView.as_view(), name="logs"),
    path("<int:lab_id>/volume-files", views.LabVolumeView.as_view(), name="volume-files"),
    path(
        "<int:lab_id>/volume-files/download",
        views.LabVolumeDownloadView.as_view(),
        name="volume-download",
    ),
    path("<int:lab_id>/force-stop", views.LabForceStopView.as_view(), name="force-stop"),
    path("<int:lab_id>/restart-node", views.LabRestartNodeView.as_view(), name="restart-node"),
    path("<int:lab_id>/stop-node", views.LabStopNodeView.as_view(), name="stop-node"),
    path("<int:lab_id>/start-node", views.LabStartNodeView.as_view(), name="start-node"),
    path("<int:lab_id>/nodes/action", views.LabNodesActionView.as_view(), name="nodes-action"),
    path(
        "<int:lab_id>/nodes/run/<int:operation_id>",
        views.LabNodesRunView.as_view(),
        name="nodes-run",
    ),
    path(
        "<int:lab_id>/nodes/<int:node_id>/login",
        views.NodeLoginView.as_view(),
        name="node-login",
    ),
    path(
        "<int:lab_id>/stacks/<int:instance_id>/login",
        views.StackLoginView.as_view(),
        name="stack-login",
    ),
    path("<int:lab_id>/duplicate", views.LabDuplicateView.as_view(), name="duplicate"),
    path("<int:lab_id>/delete", views.LabDeleteView.as_view(), name="delete"),
    path(
        "<int:lab_id>/volumes/<int:volume_id>/clear",
        views.VolumeClearView.as_view(),
        name="volume-clear",
    ),
    path("<int:lab_id>/live", views.LabLiveView.as_view(), name="live"),
    path(
        "<int:lab_id>/activity/<int:operation_id>",
        views.LabOperationView.as_view(),
        name="operation",
    ),
    path("<int:lab_id>/studio", views.LabStudioView.as_view(), name="studio"),
    path("<int:lab_id>/topology", views.TopologySaveView.as_view(), name="topology"),
    path("<int:lab_id>/validate", views.TopologyValidateView.as_view(), name="validate"),
    path("<int:lab_id>/clab-preview", views.ClabPreviewView.as_view(), name="clab-preview"),
    path("<int:lab_id>/map.json", views.MapDataView.as_view(), name="map"),
    path("<int:lab_id>/map-state.json", views.MapStateView.as_view(), name="map-state"),
    path("<int:lab_id>/map/layout", views.MapLayoutView.as_view(), name="map-layout"),
    path("<int:lab_id>/map/panel", views.MapPanelView.as_view(), name="map-panel"),
    path("<int:lab_id>/map/legend", views.MapLegendView.as_view(), name="map-legend"),
    path("<int:lab_id>/forwards/add", views.ForwardAddView.as_view(), name="forward-add"),
    path("<int:lab_id>/forwards/hint", views.ForwardHintView.as_view(), name="forward-hint"),
    path("<int:lab_id>/forwards/apply", views.ApplyNowView.as_view(), name="apply"),
    path(
        "<int:lab_id>/forwards/apply/continue",
        views.ApplyContinueView.as_view(),
        name="apply-continue",
    ),
    path(
        "<int:lab_id>/forwards/apply/cancel",
        views.ApplyCancelView.as_view(),
        name="apply-cancel",
    ),
    path(
        "<int:lab_id>/forwards/discard",
        views.ForwardDiscardAllView.as_view(),
        name="forward-discard-all",
    ),
    path(
        "<int:lab_id>/forwards/<int:forward_id>/remove",
        views.ForwardRemoveView.as_view(),
        name="forward-remove",
    ),
    path(
        "<int:lab_id>/forwards/<int:forward_id>/discard",
        views.ForwardDiscardView.as_view(),
        name="forward-discard",
    ),
    path("<int:lab_id>/ssh-config", views.LabSshConfigView.as_view(), name="ssh-config"),
    path(
        "<int:lab_id>/forwards/<int:forward_id>/web",
        views.ForwardWebView.as_view(),
        name="forward-web",
    ),
    path("<int:lab_id>/configs/download.zip", views.ConfigZipView.as_view(), name="configs-zip"),
    path("<int:lab_id>/configs/extract", views.LabExtractView.as_view(), name="configs-extract"),
    path("<int:lab_id>/import", views.LabImportIntoView.as_view(), name="import-into"),
    path("<int:lab_id>/configs/reset", views.ConfigResetView.as_view(), name="configs-reset"),
    path("<int:lab_id>/configs/<int:config_id>/", views.ConfigVersionView.as_view(), name="config"),
    path(
        "<int:lab_id>/configs/<int:config_id>/download",
        views.ConfigDownloadView.as_view(),
        name="config-download",
    ),
    path(
        "<int:lab_id>/configs/<int:config_id>/pin", views.ConfigPinView.as_view(), name="config-pin"
    ),
    path(
        "<int:lab_id>/configs/<int:config_id>/ascii",
        views.ConfigAsciiCopyView.as_view(),
        name="config-ascii",
    ),
    path(
        "<int:lab_id>/configs/<int:config_id>/delete",
        views.ConfigDeleteView.as_view(),
        name="config-delete",
    ),
    path(
        "<int:lab_id>/configs/nodes/<int:node_id>/edit",
        views.ConfigEditView.as_view(),
        name="config-edit",
    ),
    path(
        "<int:lab_id>/configs/nodes/<int:node_id>/upload",
        views.ConfigUploadView.as_view(),
        name="config-upload",
    ),
    path(
        "<int:lab_id>/configs/nodes/<int:node_id>/startup",
        views.ConfigStartupView.as_view(),
        name="config-startup",
    ),
    path(
        "<int:lab_id>/configs/nodes/<int:node_id>/diff",
        views.ConfigDiffView.as_view(),
        name="config-diff",
    ),
    path("<int:lab_id>/shares/add", views.ShareAddView.as_view(), name="share-add"),
    path("<int:lab_id>/shares/everyone", views.ShareModeView.as_view(), name="share-mode"),
    path(
        "<int:lab_id>/shares/<int:share_id>/access",
        views.ShareAccessView.as_view(),
        name="share-access",
    ),
    path(
        "<int:lab_id>/shares/<int:share_id>/remove",
        views.ShareRemoveView.as_view(),
        name="share-remove",
    ),
]
