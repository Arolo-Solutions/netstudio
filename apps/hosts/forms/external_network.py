"""External management network form of the host page (administrators)."""

from django import forms

from apps.hosts.forms.host import InvalidClassMixin
from apps.hosts.models import HostExternalNetwork

_INPUT = {"class": "form-control", "autocomplete": "off"}
_MONO = {"class": "form-control ns-mono", "autocomplete": "off"}


class HostExternalNetworkForm(InvalidClassMixin, forms.ModelForm):
    """Docker network name, subnet, gateway and description of an external network.

    The host is set by the view. While labs use the network, its name and subnet cannot
    change (their topology and addresses rely on them); the gateway and description can.
    """

    class Meta:
        model = HostExternalNetwork
        fields = ["docker_network", "subnet", "gateway", "description"]
        labels = {"docker_network": "Docker network"}
        widgets = {
            "docker_network": forms.TextInput(
                attrs={**_MONO, "list": "host-docker-networks", "placeholder": "e.g. clab-devmgmt"}
            ),
            "subnet": forms.TextInput(attrs={**_MONO, "placeholder": "e.g. 172.31.0.0/24"}),
            "gateway": forms.TextInput(attrs={**_MONO, "placeholder": "e.g. 172.31.0.254"}),
            "description": forms.TextInput(attrs=_INPUT),
        }

    def __init__(self, *args, host, **kwargs) -> None:
        """Bind the form to ``host``; lock the name and subnet of a network in use."""
        super().__init__(*args, **kwargs)
        self.instance.host = host
        self.in_use = bool(self.instance.pk) and self.instance.labs.exists()
        if self.in_use:
            for name in ("docker_network", "subnet"):
                self.fields[name].disabled = True

    def clean_docker_network(self) -> str:
        """Refuse a name already declared on the host."""
        name = self.cleaned_data["docker_network"].strip()
        taken = HostExternalNetwork.objects.filter(
            host=self.instance.host, docker_network=name
        ).exclude(pk=self.instance.pk)
        if taken.exists():
            raise forms.ValidationError(f"{name} is already an external network of this host.")
        return name

    def clean_subnet(self) -> str:
        """Strip the subnet; the model checks its form."""
        return self.cleaned_data["subnet"].strip()
