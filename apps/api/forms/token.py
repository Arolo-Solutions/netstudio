"""New API token dialog: name, scope, expiry."""

from django import forms

from apps.api.models import ApiToken
from apps.api.services.tokens import EXPIRY_DAYS

#: Value of the expiry choice "never" (administrators only).
NEVER = "never"


class ApiTokenForm(forms.Form):
    """Name, scope and expiry of a new token; "Never expires" only for administrators."""

    name = forms.CharField(
        max_length=100,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "e.g. claude-code",
            }
        ),
        error_messages={"required": "Give the token a name."},
    )
    scope = forms.ChoiceField(
        choices=ApiToken.Scope.choices,
        initial=ApiToken.Scope.READ,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
        error_messages={"required": "Pick read only or read and write."},
    )
    expiry = forms.ChoiceField(
        initial="90",
        widget=forms.Select(attrs={"class": "form-select"}),
        error_messages={"invalid_choice": "Pick an expiry of the list."},
    )

    def __init__(self, *args, admin: bool = False, **kwargs) -> None:
        """Offer 30, 90 and 365 days, and "Never" to administrators."""
        super().__init__(*args, **kwargs)
        choices = [(str(days), f"{days} days") for days in EXPIRY_DAYS]
        if admin:
            choices.append((NEVER, "Never (administrators)"))
        self.fields["expiry"].choices = choices

    @property
    def days(self) -> int | None:
        """The chosen expiry in days, None for never (after validation)."""
        value = self.cleaned_data["expiry"]
        return None if value == NEVER else int(value)
