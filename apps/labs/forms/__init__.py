"""Forms of the labs app."""

from apps.labs.forms.config import ConfigEditForm, ConfigUploadForm, startup_options
from apps.labs.forms.forward import PortForwardForm
from apps.labs.forms.lab import (
    ClabFileForm,
    LabCreateForm,
    LabDuplicateForm,
    LabImportForm,
    LabNetworkForm,
    LabSettingsForm,
)
from apps.labs.forms.node_login import NodeLoginForm
from apps.labs.forms.share import ShareAccessForm, ShareAddForm, ShareModeForm

__all__ = [
    "ConfigEditForm",
    "ConfigUploadForm",
    "LabCreateForm",
    "LabDuplicateForm",
    "ClabFileForm",
    "LabImportForm",
    "LabNetworkForm",
    "LabSettingsForm",
    "NodeLoginForm",
    "PortForwardForm",
    "ShareAccessForm",
    "ShareAddForm",
    "ShareModeForm",
    "startup_options",
]
