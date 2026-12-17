"""Forms of the Configurations tab: upload a version, pick the boot version."""

from django import forms

from apps.labs.models import NodeConfig
from apps.labs.services.configs import MAX_CONFIG_BYTES


class ConfigUploadForm(forms.Form):
    """Upload a configuration file as a new version of a node."""

    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={"class": "form-control"}),
        error_messages={"required": "Choose a configuration file."},
    )
    comment = forms.CharField(
        required=False,
        max_length=500,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )

    def clean_file(self):
        """Refuse a file larger than ``MAX_CONFIG_BYTES`` before reading it."""
        upload = self.cleaned_data["file"]
        if upload.size > MAX_CONFIG_BYTES:
            raise forms.ValidationError(
                f"The file is larger than {MAX_CONFIG_BYTES // (1024 * 1024)} MB."
            )
        return upload


class ConfigEditForm(forms.Form):
    """Edit the text of a configuration, saved as a new version of the node."""

    content = forms.CharField(
        strip=False,
        error_messages={"required": "The configuration is empty."},
        widget=forms.Textarea(
            attrs={
                "class": "form-control ns-mono lab-config-edit",
                "rows": 22,
                "spellcheck": "false",
            }
        ),
    )
    comment = forms.CharField(
        required=False,
        max_length=500,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )

    def clean_content(self) -> str:
        """Line breaks as the node writes them (``\\n``), at most ``MAX_CONFIG_BYTES``."""
        content = self.cleaned_data["content"].replace("\r\n", "\n")
        if not content.strip():
            raise forms.ValidationError("The configuration is empty.")
        if len(content.encode()) > MAX_CONFIG_BYTES:
            raise forms.ValidationError(
                f"The configuration is larger than {MAX_CONFIG_BYTES // (1024 * 1024)} MB."
            )
        return content


def startup_options(node, versions: list[NodeConfig]) -> list[tuple[str, str]]:
    """Return the choices of the "Boots at next start with" select of ``node``.

    Values: ``latest``, ``template`` or the id of a version.
    """
    latest = versions[0] if versions else None
    options = [
        (
            "latest",
            f"Latest saved version (v{latest.version})"
            if latest
            else "Latest saved version (none yet)",
        )
    ]
    for config in versions:
        label = f"v{config.version}"
        if config.comment:
            label += f" · {config.comment}"
        options.append((str(config.pk), label))
    options.append(("template", "Template default"))
    return options
