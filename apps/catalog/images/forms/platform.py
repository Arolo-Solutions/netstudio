"""Vendor and OS / model of an image, set by an administrator.

Both optional: an empty field shows the derived value again (``services.platform``).
"""

from django import forms

from apps.catalog.models import Image

_INPUT = {"class": "form-control", "autocomplete": "off", "maxlength": 100}


class ImagePlatformForm(forms.ModelForm):
    """Set or clear the vendor and the OS / model of one image."""

    class Meta:
        model = Image
        fields = ["vendor", "os_model"]
        labels = {"vendor": "Vendor", "os_model": "OS / model"}
        widgets = {
            "vendor": forms.TextInput(attrs=_INPUT),
            "os_model": forms.TextInput(attrs=_INPUT),
        }

    def __init__(self, *args, derived=None, **kwargs) -> None:
        """Show the derived values as placeholders."""
        super().__init__(*args, **kwargs)
        self.derived = derived
        if derived is not None:
            self.fields["vendor"].widget.attrs["placeholder"] = derived.vendor
            self.fields["os_model"].widget.attrs["placeholder"] = derived.os
