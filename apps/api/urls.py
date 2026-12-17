"""URLs of the public API, under ``/api/v1/``."""

from django.urls import path

from apps.api.views import accounts, builds, git, hosts, images, rest, templates
from apps.api.views.openapi import OpenApiView

app_name = "api"

LAB = "labs/<int:lab_id>"

urlpatterns = [
    path("openapi.json", OpenApiView.as_view(), name="openapi"),
    path("me", rest.MeView.as_view(), name="me"),
    path("settings", rest.SettingsView.as_view(), name="settings"),
    path("ssh-config", rest.SshConfigView.as_view(), name="ssh-config"),
    path("hosts", rest.HostListView.as_view(), name="hosts"),
    path("hosts/<int:host_id>", rest.HostDetailView.as_view(), name="host"),
    path(
        "hosts/<int:host_id>/maintenance",
        rest.HostMaintenanceView.as_view(),
        name="host-maintenance",
    ),
    path("hosts/<int:host_id>/prune", rest.HostPruneView.as_view(), name="host-prune"),
    path(
        "hosts/<int:host_id>/enrollment-token",
        hosts.HostTokenView.as_view(),
        name="host-token",
    ),
    path("hosts/<int:host_id>/revoke", hosts.HostRevokeView.as_view(), name="host-revoke"),
    path("hosts/<int:host_id>/networks", hosts.HostNetworkListView.as_view(), name="host-networks"),
    path(
        "hosts/<int:host_id>/networks/<int:network_id>",
        hosts.HostNetworkView.as_view(),
        name="host-network",
    ),
    path("hosts/<int:host_id>/images", hosts.HostImageListView.as_view(), name="host-images"),
    path(
        "hosts/<int:host_id>/images/<int:image_id>",
        hosts.HostImageView.as_view(),
        name="host-image",
    ),
    path("hosts/<int:host_id>/volumes", hosts.HostVolumeListView.as_view(), name="host-volumes"),
    path(
        "hosts/<int:host_id>/volumes/<str:name>",
        hosts.HostVolumeView.as_view(),
        name="host-volume",
    ),
    path("hosts/<int:host_id>/checks", hosts.HostCheckListView.as_view(), name="host-checks"),
    path(
        "hosts/<int:host_id>/unmanaged",
        hosts.HostUnmanagedListView.as_view(),
        name="host-unmanaged",
    ),
    path(
        "hosts/<int:host_id>/unmanaged/<str:name>/read",
        hosts.HostUnmanagedReadView.as_view(),
        name="host-unmanaged-read",
    ),
    path(
        "hosts/<int:host_id>/unmanaged/<str:name>/proposal",
        hosts.HostUnmanagedProposalView.as_view(),
        name="host-unmanaged-proposal",
    ),
    path(
        "hosts/<int:host_id>/unmanaged/<str:name>/manage",
        hosts.HostUnmanagedManageView.as_view(),
        name="host-unmanaged-manage",
    ),
    path("hosts/<int:host_id>/refresh", rest.HostRefreshView.as_view(), name="host-refresh"),
    path("images", rest.ImageListView.as_view(), name="images"),
    path("images/pull", rest.ImagePullView.as_view(), name="image-pull"),
    path("images/<int:image_id>", images.ImageView.as_view(), name="image"),
    path("images/<int:image_id>/check", images.ImageCheckView.as_view(), name="image-check"),
    path("images/<int:image_id>/repull", images.ImageRepullView.as_view(), name="image-repull"),
    path("images/build-sources", builds.BuildSourceListView.as_view(), name="build-sources"),
    path(
        "images/build-sources/<int:source_id>",
        builds.BuildSourceView.as_view(),
        name="build-source",
    ),
    path(
        "images/build-sources/<int:source_id>/scan",
        builds.BuildSourceScanView.as_view(),
        name="build-source-scan",
    ),
    path(
        "images/build-sources/<int:source_id>/refs",
        builds.BuildSourceRefsView.as_view(),
        name="build-source-refs",
    ),
    path(
        "images/build-sources/<int:source_id>/recipes",
        builds.BuildSourceRecipesView.as_view(),
        name="build-source-recipes",
    ),
    path("images/builds", builds.BuildListView.as_view(), name="builds"),
    path(
        "images/builds/vendor-files",
        builds.VendorFileListView.as_view(),
        name="vendor-files",
    ),
    path(
        "images/builds/vendor-files/<int:upload_id>",
        builds.VendorFileView.as_view(),
        name="vendor-file",
    ),
    path("images/builds/<int:build_id>", builds.BuildView.as_view(), name="build"),
    path(
        "images/builds/<int:build_id>/cancel",
        builds.BuildCancelView.as_view(),
        name="build-cancel",
    ),
    path("images/uploads", images.UploadListView.as_view(), name="uploads"),
    path("images/uploads/<int:upload_id>", images.UploadView.as_view(), name="upload"),
    path(
        "images/uploads/<int:upload_id>/chunk",
        images.UploadChunkView.as_view(),
        name="upload-chunk",
    ),
    path("images/registries", images.RegistryListView.as_view(), name="registries"),
    path(
        "images/registries/<int:registry_id>",
        images.RegistryView.as_view(),
        name="registry",
    ),
    path(
        "images/registries/<int:registry_id>/test",
        images.RegistryTestView.as_view(),
        name="registry-test",
    ),
    path(
        "images/registries/<int:registry_id>/repositories",
        images.RegistryRepositoriesView.as_view(),
        name="registry-repositories",
    ),
    path(
        "images/registries/<int:registry_id>/tags",
        images.RegistryTagsView.as_view(),
        name="registry-tags",
    ),
    path("templates", templates.TemplateListView.as_view(), name="templates"),
    path(
        "templates/<int:template_id>",
        templates.TemplateView.as_view(),
        name="template",
    ),
    path(
        "templates/<int:template_id>/enabled",
        templates.TemplateEnabledView.as_view(),
        name="template-enabled",
    ),
    path(
        "template-defaults",
        templates.TemplateDefaultsView.as_view(),
        name="template-defaults",
    ),
    path("stacks", rest.StackListView.as_view(), name="stacks"),
    path("stacks/<int:stack_id>", rest.StackView.as_view(), name="stack"),
    path(
        "stacks/<int:stack_id>/enabled",
        rest.StackEnabledView.as_view(),
        name="stack-enabled",
    ),
    path("packs", rest.PackListView.as_view(), name="packs"),
    path("packs/<int:pack_id>", rest.PackView.as_view(), name="pack"),
    path("packs/<int:pack_id>/files", rest.PackFileListView.as_view(), name="pack-files"),
    path(
        "packs/<int:pack_id>/files/<int:file_id>",
        rest.PackFileView.as_view(),
        name="pack-file",
    ),
    *(
        path(
            f"packs/<int:pack_id>/{action}",
            rest.PackActionView.as_view(action=action),
            name=f"pack-{action}",
        )
        for action in ("read-version", "move-to-git")
    ),
    path("pack-sources", rest.PackSourceListView.as_view(), name="pack-sources"),
    path("pack-sources/<int:source_id>", rest.PackSourceView.as_view(), name="pack-source"),
    path(
        "pack-sources/<int:source_id>/refresh",
        rest.PackSourceRefreshView.as_view(),
        name="pack-source-refresh",
    ),
    path(
        "pack-sources/<int:source_id>/folders",
        rest.PackSourceFoldersView.as_view(),
        name="pack-source-folders",
    ),
    path(
        "pack-sources/<int:source_id>/packs",
        rest.PackSourcePackView.as_view(),
        name="pack-source-packs",
    ),
    path("teams", accounts.TeamListView.as_view(), name="teams"),
    path("teams/<int:team_id>", accounts.TeamView.as_view(), name="team"),
    path("users", accounts.UserListView.as_view(), name="users"),
    path("users/<int:user_id>", accounts.UserView.as_view(), name="user"),
    *(
        path(
            f"users/<int:user_id>/{field}",
            accounts.UserSetView.as_view(field=field),
            name=f"user-{field}",
        )
        for field in ("role", "password", "active")
    ),
    path("labs", rest.LabListView.as_view(), name="labs"),
    path("labs/import", rest.LabImportView.as_view(), name="lab-import"),
    path(LAB, rest.LabDetailView.as_view(), name="lab"),
    path(f"{LAB}/import", rest.LabImportIntoView.as_view(), name="lab-import-into"),
    path(f"{LAB}/duplicate", rest.LabDuplicateView.as_view(), name="lab-duplicate"),
    path(f"{LAB}/export", rest.LabExportView.as_view(), name="lab-export"),
    path(f"{LAB}/clab.yml", rest.LabClabYamlView.as_view(), name="lab-clab-yaml"),
    path(f"{LAB}/ssh-config", rest.LabSshConfigView.as_view(), name="lab-ssh-config"),
    path(f"{LAB}/topology", rest.TopologyView.as_view(), name="lab-topology"),
    path(f"{LAB}/validate", rest.ValidateView.as_view(), name="lab-validate"),
    path(f"{LAB}/nodes", rest.NodeListView.as_view(), name="lab-nodes"),
    path(f"{LAB}/nodes/<str:node>", rest.NodeView.as_view(), name="lab-node"),
    path(f"{LAB}/links", rest.LinkListView.as_view(), name="lab-links"),
    path(f"{LAB}/links/<int:link>", rest.LinkView.as_view(), name="lab-link"),
    *(
        path(f"{LAB}/{action}", rest.LabActionView.as_view(action=action), name=f"lab-{action}")
        for action in (
            "start",
            "stop",
            "pause",
            "resume",
            "apply",
            "force-stop",
            "refresh",
            "continue",
            "cancel",
        )
    ),
    path(f"{LAB}/state", rest.LabStateView.as_view(), name="lab-state"),
    path(f"{LAB}/metrics", rest.LabMetricsView.as_view(), name="lab-metrics"),
    path(f"{LAB}/access", rest.LabAccessView.as_view(), name="lab-access"),
    path(f"{LAB}/forwards", rest.ForwardListView.as_view(), name="lab-forwards"),
    path(
        f"{LAB}/forwards/<int:forward_id>",
        rest.ForwardDetailView.as_view(),
        name="lab-forward",
    ),
    path(
        f"{LAB}/forwards/discard",
        rest.ForwardDiscardView.as_view(),
        name="lab-forwards-discard",
    ),
    path(
        f"{LAB}/forwards/<int:forward_id>/discard",
        rest.ForwardDiscardView.as_view(),
        name="lab-forward-discard",
    ),
    path(f"{LAB}/configs", rest.ConfigListView.as_view(), name="lab-configs"),
    path(f"{LAB}/configs/reset", rest.ConfigResetView.as_view(), name="lab-configs-reset"),
    path(f"{LAB}/configs/zip", rest.ConfigZipView.as_view(), name="lab-configs-zip"),
    *(
        path(
            f"{LAB}/nodes/<str:node>/{action}",
            rest.NodeActionView.as_view(action=action),
            name=f"node-{action}",
        )
        for action in ("restart", "stop", "start")
    ),
    path(f"{LAB}/exec", rest.LabExecView.as_view(), name="lab-exec"),
    path(f"{LAB}/node-actions", rest.NodesActionView.as_view(), name="lab-node-actions"),
    path(f"{LAB}/nodes/<str:node>/startup", rest.NodeStartupView.as_view(), name="node-startup"),
    path(f"{LAB}/nodes/<str:node>/login", rest.NodeLoginView.as_view(), name="node-login"),
    path(
        f"{LAB}/instances/<str:instance>/login",
        rest.InstanceLoginView.as_view(),
        name="instance-login",
    ),
    *(
        path(
            f"{LAB}/nodes/<str:node>/configs/<str:version>/{action}",
            rest.NodeConfigActionView.as_view(action=action),
            name=f"node-config-{action}",
        )
        for action in ("pin", "ascii-copy")
    ),
    path(
        f"{LAB}/nodes/<str:node>/configs",
        rest.NodeConfigUploadView.as_view(),
        name="node-configs",
    ),
    path(
        f"{LAB}/nodes/<str:node>/configs/diff",
        rest.NodeConfigDiffView.as_view(),
        name="node-config-diff",
    ),
    path(
        f"{LAB}/nodes/<str:node>/configs/<str:version>",
        rest.NodeConfigView.as_view(),
        name="node-config",
    ),
    path(f"{LAB}/extract", rest.ExtractView.as_view(), name="lab-extract"),
    path(f"{LAB}/git", rest.GitStatusView.as_view(), name="lab-git"),
    path(f"{LAB}/git/link", git.GitLinkView.as_view(), name="git-link"),
    path(f"{LAB}/git/test", git.GitLinkActionView.as_view(action="test"), name="git-test"),
    path(f"{LAB}/git/key", git.GitLinkActionView.as_view(action="key"), name="git-key"),
    path(
        f"{LAB}/git/host-key/accept",
        git.GitLinkActionView.as_view(action="accept"),
        name="git-host-key-accept",
    ),
    *(
        path(f"{LAB}/git/{action}", rest.GitActionView.as_view(action=action), name=f"git-{action}")
        for action in ("commit", "push", "pull")
    ),
    path(f"{LAB}/instances", rest.InstanceListView.as_view(), name="lab-instances"),
    path(f"{LAB}/instances/<str:instance>", rest.InstanceView.as_view(), name="lab-instance"),
    *(
        path(
            f"{LAB}/instances/<str:instance>/{action}",
            rest.InstanceActionView.as_view(action=action),
            name=f"instance-{action}",
        )
        for action in ("provision", "reset", "forget")
    ),
    path(
        f"{LAB}/instances/<str:instance>/settings",
        rest.InstanceSettingsView.as_view(),
        name="instance-settings",
    ),
    path(f"{LAB}/packs", rest.LabPacksView.as_view(), name="lab-packs"),
    path(f"{LAB}/packs/apply", rest.LabPacksApplyView.as_view(), name="lab-packs-apply"),
    *(
        path(
            f"{LAB}/packs/<int:pack_id>/{action}",
            rest.LabPackView.as_view(action=action),
            name=f"lab-pack-{action}",
        )
        for action in ("add", "remove", "up", "down", "include", "exclude", "pin", "update")
    ),
    path(f"{LAB}/packs/<int:pack_id>/refs", rest.PackRefsView.as_view(), name="pack-refs"),
    path(f"{LAB}/nodes/<str:node>/logs", rest.NodeLogsView.as_view(), name="node-logs"),
    path(
        f"{LAB}/volumes/<int:volume_id>/clear",
        rest.VolumeClearView.as_view(),
        name="volume-clear",
    ),
    path(
        f"{LAB}/volumes/<int:volume_id>/list",
        rest.VolumeReadView.as_view(file=False),
        name="volume-list",
    ),
    path(
        f"{LAB}/volumes/<int:volume_id>/read",
        rest.VolumeReadView.as_view(file=True),
        name="volume-read",
    ),
    path(f"{LAB}/reads/<int:operation_id>", rest.ReadResultView.as_view(), name="read-result"),
    path(
        f"{LAB}/reads/<int:operation_id>/download",
        rest.ReadDownloadView.as_view(),
        name="read-download",
    ),
    path(f"{LAB}/operations", rest.LabOperationsView.as_view(), name="lab-operations"),
    path(f"{LAB}/shares", rest.SharesView.as_view(), name="lab-shares"),
    path(f"{LAB}/shares/everyone", rest.ShareEveryoneView.as_view(), name="lab-shares-everyone"),
    path(f"{LAB}/shares/<int:share_id>", rest.ShareView.as_view(), name="lab-share"),
    path("operations", rest.OperationListView.as_view(), name="operations"),
    path("operations/<int:operation_id>", rest.OperationView.as_view(), name="operation"),
]
