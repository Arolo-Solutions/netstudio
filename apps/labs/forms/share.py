"""Share forms: who can open a lab (Everyone or selected users and teams), add a user or
a team, change an access.

The access choices are the share levels: read-only, read-write and admin.
"""

from django import forms

from apps.core.widgets import AdvancedSelect
from apps.labs.models import LabShare

_SELECT = {"class": "form-select"}


#: The access choice of the lab dialog and of the Shares panel.
SELECTED, EVERYONE = "selected", "everyone"
MODE_CHOICES = [(SELECTED, "Selected users and teams"), (EVERYONE, "Everyone")]


class ShareModeForm(forms.Form):
    """Everyone at one level, or only the selected users and teams."""

    mode = forms.ChoiceField(
        choices=MODE_CHOICES,
        initial=SELECTED,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
        error_messages={"required": "Pick Everyone or Selected users and teams."},
    )
    everyone_access = forms.ChoiceField(
        choices=LabShare.Access.choices,
        initial=LabShare.Access.READ,
        required=False,
        widget=forms.Select(attrs={**_SELECT, "aria-label": "Access of everyone"}),
    )

    def clean(self) -> dict:
        """Set ``everyone_access`` from the mode (``everyone_level``)."""
        cleaned = super().clean()
        cleaned["everyone_access"] = everyone_level(cleaned)
        return cleaned


def everyone_level(cleaned: dict) -> str:
    """Return the Everyone access of a cleaned access choice: its level, or ``""`` for
    selected users and teams."""
    if cleaned.get("mode") == EVERYONE:
        return cleaned.get("everyone_access") or LabShare.Access.READ
    return ""


class ShareAddForm(forms.Form):
    """Add a share: ``target`` is ``user:<id>`` or ``team:<id>``."""

    target = forms.CharField(
        widget=AdvancedSelect(search="Search a user or a team..."),
        error_messages={"required": "Pick a user or a team."},
    )
    access = forms.ChoiceField(
        choices=LabShare.Access.choices,
        initial=LabShare.Access.READ,
        widget=forms.Select(attrs=_SELECT),
    )


class ShareAccessForm(forms.Form):
    """Change the access of a share."""

    access = forms.ChoiceField(choices=LabShare.Access.choices)
