"""Local accounts (Users tab): create a user, set the password of a user, change one's own.

The passwords are checked by the validators of ``AUTH_PASSWORD_VALIDATORS``, through Django's
password forms. The templates render the fields by hand (``user/partials/field.html``).
"""

from django import forms
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm, UserCreationForm

from apps.accounts.models import User
from apps.accounts.roles import DEFAULT_ROLE, Role

#: Help under the first password field: the rules of the validators, in plain words.
PASSWORD_HELP = (
    "At least 8 characters, not only digits, not a common password and not close to the "
    "username or the name."
)
_MISMATCH = {"password_mismatch": "The two passwords differ."}


class UserCreateForm(UserCreationForm):
    """A local account: username, optional email and name, role and password."""

    error_messages = {**UserCreationForm.error_messages, **_MISMATCH}

    role = forms.ChoiceField(
        choices=Role.choices,
        initial=DEFAULT_ROLE,
        error_messages={"invalid_choice": "Pick one of the three roles."},
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email", "first_name", "last_name")

    def __init__(self, *args, **kwargs) -> None:
        """Say the password rules in plain words."""
        super().__init__(*args, **kwargs)
        self.fields["password1"].help_text = PASSWORD_HELP

    def clean_email(self) -> str:
        """Refuse an email another account has: the SSO links an account by its email."""
        email = self.cleaned_data.get("email", "").strip()
        if email and User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Another account has this email.")
        return email


class UserPasswordForm(SetPasswordForm):
    """A new password for a local account, set by an administrator."""

    error_messages = {**SetPasswordForm.error_messages, **_MISMATCH}

    def __init__(self, *args, **kwargs) -> None:
        """Say the password rules in plain words."""
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].help_text = PASSWORD_HELP


class OwnPasswordForm(PasswordChangeForm):
    """The signed-in user changes their own password: the current one, then the new one."""

    error_messages = {
        **PasswordChangeForm.error_messages,
        **_MISMATCH,
        "password_incorrect": "This is not your current password.",
    }

    def __init__(self, *args, **kwargs) -> None:
        """Say the password rules in plain words."""
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].help_text = PASSWORD_HELP
