"""Add port forward form of the Access tab and the map node panel."""

from django import forms

from apps.core.widgets import AdvancedSelect
from apps.labs.models import Lab, PortForward

_INPUT = {"class": "form-control ns-mono", "autocomplete": "off"}
_SELECT = {"class": "form-select"}


class NodeChoiceField(forms.ModelChoiceField):
    """Nodes shown by name."""

    def label_from_instance(self, obj) -> str:
        """Return the node name."""
        return obj.name


class PortForwardForm(forms.Form):
    """A new rule: node, node port and protocol, an optional host port, a description.

    Only nodes on the management network are offered: a forward reaches a node on its
    management interface. The host port must be in the range of the lab host; the
    service checks that it is free (``forwards.change_forwards``).
    """

    node = NodeChoiceField(
        queryset=None,
        empty_label=None,
        widget=AdvancedSelect(search="Search a node..."),
        error_messages={"required": "Pick a node.", "invalid_choice": "Pick a node of the list."},
    )
    protocol = forms.ChoiceField(
        choices=PortForward.Protocol.choices,
        initial=PortForward.Protocol.TCP,
        widget=forms.Select(attrs=_SELECT),
    )
    node_port = forms.IntegerField(
        min_value=1,
        max_value=65535,
        widget=forms.TextInput(attrs={**_INPUT, "inputmode": "numeric"}),
        error_messages={
            "required": "Give the port the node listens on.",
            "invalid": "A port is a number from 1 to 65535.",
            "min_value": "A port is a number from 1 to 65535.",
            "max_value": "A port is a number from 1 to 65535.",
        },
    )
    host_port = forms.IntegerField(
        required=False,
        widget=forms.TextInput(attrs={**_INPUT, "inputmode": "numeric"}),
        error_messages={"invalid": "A port is a number."},
    )
    description = forms.CharField(
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )
    web = forms.ChoiceField(
        required=False,
        choices=[("", "From the template"), *PortForward.Web.choices],
        widget=forms.Select(attrs=_SELECT),
        error_messages={"invalid_choice": "Choose none, http or https."},
    )

    def __init__(self, *args, lab: Lab, **kwargs) -> None:
        """Offer the nodes of ``lab`` that are on the management network."""
        super().__init__(*args, **kwargs)
        self.lab = lab
        self.fields["node"].queryset = lab.nodes.filter(mgmt_on=True).order_by("name")

    def clean(self) -> dict:
        """A UDP port is never a web app (issue #4)."""
        cleaned = super().clean()
        web = cleaned.get("web")
        if web and web != PortForward.Web.NONE and cleaned.get("protocol") == "udp":
            self.add_error("web", "A UDP port is never a web app.")
        return cleaned

    def add_error(self, field, error) -> None:
        """Record the error and mark the widget of ``field`` ``is-invalid``.

        Also used by the view for the errors of ``change_forwards`` (host port taken...).
        """
        super().add_error(field, error)
        names = [field] if field else []
        if field is None and hasattr(error, "error_dict"):
            names = list(error.error_dict)
        for name in names:
            if name in self.fields:
                attrs = self.fields[name].widget.attrs
                if "is-invalid" not in attrs.get("class", ""):
                    attrs["class"] = f"{attrs.get('class', '')} is-invalid".strip()

    def clean_host_port(self) -> int | None:
        """Refuse a host port outside the range of the lab host."""
        port = self.cleaned_data.get("host_port")
        host = self.lab.host
        if port is not None and not host.port_range_start <= port <= host.port_range_end:
            raise forms.ValidationError(f"Pick a port in the range {host.port_range}.")
        return port
