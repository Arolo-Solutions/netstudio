"""Host form: the "Add host" page and the Settings tab of the host page."""

import ipaddress
import re

from django import forms

from apps.hosts.models import Host
from apps.hosts.models.host import PORT_MAX, PORT_MIN
from apps.hosts.services import port_range_error, subnet_pool_error

_INPUT = {"class": "form-control", "autocomplete": "off"}
_MONO = {"class": "form-control ns-mono", "autocomplete": "off"}
_RANGE = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")
_RANGE_FORMAT = "Use the form 20000-29999."
#: One DNS label: letters, digits and hyphens, not starting or ending with a hyphen.
_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)\Z")
_ADDRESS_ERROR = "Enter an FQDN or an IP address, for example lab-host-1.example.net or 10.10.4.23."
#: The rule of host names, said the same way by the help text and the error (SlugField).
NAME_RULE = "Lowercase letters, digits, hyphens and underscores"


def is_host_address(value: str) -> bool:
    """Return True when ``value`` is an IPv4 or IPv6 address, or a DNS name."""
    if "%" in value:
        return False  # an IPv6 scope id (fe80::1%eth0) is local to one machine
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        return True
    name = value[:-1] if value.endswith(".") else value
    if not name or len(name) > 253:
        return False
    labels = name.split(".")
    if labels[-1].isdigit():
        return False  # a dotted number that is not a valid IP address
    return all(_LABEL.match(label) for label in labels)


class InvalidClassMixin:
    """Add ``is-invalid`` to the widget of every field in error, so ``{{ field }}`` renders it.

    The templates render the label, the field and its ``.invalid-feedback`` by hand.
    """

    def full_clean(self) -> None:
        """Validate, then mark the widgets of the fields in error."""
        super().full_clean()
        for name in self.errors:
            if name in self.fields:
                attrs = self.fields[name].widget.attrs
                attrs["class"] = f"{attrs.get('class', '')} is-invalid".strip()


class HostForm(InvalidClassMixin, forms.ModelForm):
    """Name, addresses, lab resources and note of a host.

    The port range is one field (``20000-29999``) split into
    ``port_range_start`` and ``port_range_end``.
    """

    port_range = forms.CharField(
        label="Port range for port forwards",
        widget=forms.TextInput(attrs={**_MONO, "placeholder": "e.g. 20000-29999"}),
    )

    class Meta:
        model = Host
        fields = ["name", "description", "address", "public_address", "mgmt_pool"]
        fields += ["note"]
        labels = {
            "name": "Name",
            "description": "Description",
            "address": "Address",
            "public_address": "Public address",
            "mgmt_pool": "Management subnet pool",
            "note": "Note",
        }
        widgets = {
            "name": forms.TextInput(attrs=_MONO),
            "description": forms.TextInput(attrs=_INPUT),
            "address": forms.TextInput(attrs=_MONO),
            "public_address": forms.TextInput(attrs={**_MONO, "placeholder": "Same as address"}),
            "mgmt_pool": forms.TextInput(attrs={**_MONO, "placeholder": "e.g. 172.20.0.0/16"}),
            "note": forms.Textarea(attrs={**_INPUT, "rows": 2}),
        }
        error_messages = {
            "name": {
                "invalid": f"Use {NAME_RULE.lower()} only.",
                "unique": "A host with this name already exists.",
            },
        }

    def __init__(self, *args, **kwargs) -> None:
        """Show the port range of an existing host as ``start-end``."""
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.is_bound:
            self.initial["port_range"] = self.instance.port_range

    def clean_name(self) -> str:
        """Store host names in lowercase, like the slugs of labs."""
        return self.cleaned_data["name"].lower()

    def clean_address(self) -> str:
        """Accept an FQDN or an IP address only."""
        value = self.cleaned_data["address"].strip()
        if not is_host_address(value):
            raise forms.ValidationError(_ADDRESS_ERROR)
        return value

    def clean_public_address(self) -> str:
        """Accept an empty value, an FQDN or an IP address."""
        value = self.cleaned_data["public_address"].strip()
        if value and not is_host_address(value):
            raise forms.ValidationError(_ADDRESS_ERROR)
        return value

    def clean_port_range(self) -> tuple[int, int]:
        """Parse ``start-end`` and check the bounds."""
        match = _RANGE.match(self.cleaned_data["port_range"])
        if not match:
            raise forms.ValidationError(f"Enter a range of ports. {_RANGE_FORMAT}")
        start, end = int(match.group(1)), int(match.group(2))
        if start >= end:
            raise forms.ValidationError(
                f"The end of the range must be greater than the start. {_RANGE_FORMAT}"
            )
        if start < PORT_MIN or end > PORT_MAX:
            raise forms.ValidationError(f"Ports must be between {PORT_MIN} and {PORT_MAX}.")
        return start, end

    def clean(self) -> dict:
        """Refuse a port range or a pool that shrinks below what the labs use."""
        cleaned = super().clean()
        port_range = cleaned.get("port_range")
        if port_range and (error := port_range_error(self.instance, *port_range)):
            self.add_error("port_range", error)
        pool = cleaned.get("mgmt_pool")
        if pool and (error := subnet_pool_error(self.instance, pool)):
            self.add_error("mgmt_pool", error)
        return cleaned

    def _post_clean(self) -> None:
        """Copy the parsed port range onto the host before the model validation runs."""
        port_range = self.cleaned_data.get("port_range")
        if port_range:
            self.instance.port_range_start, self.instance.port_range_end = port_range
        super()._post_clean()

    def add_error(self, field, error) -> None:
        """Show model errors on the port range bounds on the single ``port_range`` field."""
        if isinstance(error, forms.ValidationError) and hasattr(error, "error_dict"):
            moved = {}
            for name, errors in error.error_dict.items():
                target = "port_range" if name.startswith("port_range_") else name
                moved.setdefault(target, []).extend(errors)
            error = forms.ValidationError(moved)
        elif field in ("port_range_start", "port_range_end"):
            field = "port_range"
        super().add_error(field, error)


class ConfirmNameForm(InvalidClassMixin, forms.Form):
    """Confirmation of a destructive action by typing the host name (as for "Revoke daemon")."""

    confirm = forms.CharField(
        label="Type the host name to confirm", widget=forms.TextInput(attrs=_MONO)
    )

    def __init__(self, *args, host: Host, **kwargs) -> None:
        """Keep the host whose name must be typed."""
        super().__init__(*args, **kwargs)
        self.host = host

    def clean_confirm(self) -> str:
        """Refuse anything but the exact host name."""
        value = self.cleaned_data["confirm"].strip()
        if value != self.host.name:
            raise forms.ValidationError("Type the host name exactly as shown.")
        return value
