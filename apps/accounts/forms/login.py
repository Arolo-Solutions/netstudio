"""Username and password sign-in form, checked by ``ModelBackend``."""

from django import forms
from django.contrib.auth.forms import AuthenticationForm

_INPUT = {"class": "form-control", "autocomplete": "off"}


class LoginForm(AuthenticationForm):
    """Django's authentication form with the Arolo UI widget classes.

    ``user/login.html`` renders ``{{ form.username }}`` and ``{{ form.password }}``: the
    widgets carry the classes, and ``is-invalid`` once their field has an error.
    """

    username = forms.CharField(
        max_length=150, widget=forms.TextInput(attrs={**_INPUT, "autofocus": True})
    )
    password = forms.CharField(strip=False, widget=forms.PasswordInput(attrs=_INPUT))

    def get_invalid_login_error(self):
        """Say why when the backend that could not answer left its message on the request."""
        problem = getattr(self.request, "sign_in_problem", "")
        return forms.ValidationError(problem) if problem else super().get_invalid_login_error()

    def full_clean(self) -> None:
        """Validate, then mark the widgets of the fields in error."""
        super().full_clean()
        for name in self.errors:
            if name in self.fields:
                attrs = self.fields[name].widget.attrs
                attrs["class"] = f"{attrs.get('class', '')} is-invalid".strip()
