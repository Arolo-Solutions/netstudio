"""Views of the catalog app, one file per view group."""

from apps.catalog.views.actions import (
    TemplateDeleteView,
    TemplateDisableView,
    TemplateEnableView,
)
from apps.catalog.views.edit import TemplateCreateView, TemplateDetailView, TemplateRefillView
from apps.catalog.views.list import TemplateListView
from apps.catalog.views.pack_sources import (
    PackMoveToGitView,
    PackReadVersionView,
    PackSourceAuthHintView,
    PackSourceCreateView,
    PackSourceDeleteView,
    PackSourceEditView,
    PackSourcePreviewView,
    PackSourceRefreshView,
    PackSourceView,
)
from apps.catalog.views.packs import (
    PackCreateView,
    PackDeleteView,
    PackDetailView,
    PackFileDeleteView,
    PackFileDownloadView,
    PackFileUploadView,
    PackHowtoView,
    PackListView,
)
from apps.catalog.views.stacks import (
    StackCreateView,
    StackDeleteView,
    StackDetailView,
    StackEnableView,
)
from apps.catalog.views.step_file import StepFileView
from apps.catalog.views.steps_check import (
    PackStepsFilesView,
    StepArgsView,
    StepKeepView,
    StepsCheckView,
    StepsValuesView,
)

__all__ = [
    "StepFileView",
    "StepsCheckView",
    "StepsValuesView",
    "PackStepsFilesView",
    "StepArgsView",
    "StepKeepView",
    "PackMoveToGitView",
    "PackReadVersionView",
    "PackSourceAuthHintView",
    "PackSourcePreviewView",
    "PackSourceCreateView",
    "PackSourceDeleteView",
    "PackSourceEditView",
    "PackSourceRefreshView",
    "PackSourceView",
    "PackCreateView",
    "PackHowtoView",
    "PackDeleteView",
    "PackDetailView",
    "PackFileDeleteView",
    "PackFileDownloadView",
    "PackFileUploadView",
    "PackListView",
    "StackCreateView",
    "StackDeleteView",
    "StackDetailView",
    "StackEnableView",
    "TemplateCreateView",
    "TemplateDeleteView",
    "TemplateDetailView",
    "TemplateDisableView",
    "TemplateEnableView",
    "TemplateListView",
    "TemplateRefillView",
]
