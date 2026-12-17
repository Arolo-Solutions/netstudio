"""Views of the images app, one file per view group."""

from apps.catalog.images.views.actions import ImageDeleteView, ImagePlatformView, ImagePushView
from apps.catalog.images.views.builds import (
    BuildCancelView,
    BuildFieldsView,
    BuildSourceCreateView,
    BuildSourceDeleteView,
    BuildSourceEditView,
    BuildSourceRefsView,
    BuildSourceScanView,
    BuildView,
    VendorFileDeleteView,
)
from apps.catalog.images.views.library import ImageListView
from apps.catalog.images.views.pull import (
    PullFolderView,
    PullReferenceView,
    PullRegistryView,
    PullRepositoriesView,
    PullStatusView,
    PullTagsView,
    PullView,
)
from apps.catalog.images.views.registries import (
    RegistryCreateView,
    RegistryDeleteView,
    RegistryEditView,
    RegistryFormTestView,
    RegistryTestView,
)
from apps.catalog.images.views.update import ImageCheckView, ImageRepullView
from apps.catalog.images.views.upload import (
    UploadChunkView,
    UploadDetailView,
    UploadStatusView,
    UploadView,
)

__all__ = [
    "BuildCancelView",
    "VendorFileDeleteView",
    "BuildFieldsView",
    "BuildSourceCreateView",
    "BuildSourceDeleteView",
    "BuildSourceEditView",
    "BuildSourceRefsView",
    "BuildSourceScanView",
    "BuildView",
    "ImageCheckView",
    "ImageDeleteView",
    "ImageListView",
    "ImagePlatformView",
    "ImagePushView",
    "ImageRepullView",
    "PullFolderView",
    "PullReferenceView",
    "PullStatusView",
    "PullRegistryView",
    "PullRepositoriesView",
    "PullTagsView",
    "PullView",
    "RegistryCreateView",
    "RegistryDeleteView",
    "RegistryEditView",
    "RegistryFormTestView",
    "RegistryTestView",
    "UploadChunkView",
    "UploadDetailView",
    "UploadStatusView",
    "UploadView",
]
