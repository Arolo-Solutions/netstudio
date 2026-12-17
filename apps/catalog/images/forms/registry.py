"""Registry form ("Add a registry" dialog).

The password or token is a plain form field (``secret``), never rendered back: left empty on
edit, the stored secret is kept, unless the URL or the authentication type changes (it must then
be typed again: a password is not a token).
Choosing "Anonymous" drops the user and the secret.
"""

from django import forms

from apps.catalog.images.services.registry import is_valid_url, normalize_url
from apps.catalog.models import DOCKER_HUB_HOSTS, DOCKER_HUB_URL, Registry

_INPUT = {"class": "form-control", "autocomplete": "off"}
_MONO = {"class": "form-control ns-mono", "autocomplete": "off"}


class RegistryForm(forms.ModelForm):
    """Create or edit a registry."""

    secret = forms.CharField(
        label="Password or token",
        required=False,
        strip=False,
        widget=forms.PasswordInput(attrs=_MONO, render_value=False),
        help_text="Stored encrypted, never shown again.",
    )

    class Meta:
        model = Registry
        fields = ["name", "url", "auth", "username"]
        widgets = {
            "name": forms.TextInput(attrs=_INPUT),
            "url": forms.TextInput(attrs={**_MONO, "placeholder": "e.g. registry.example.com"}),
            "auth": forms.RadioSelect,
            "username": forms.TextInput(attrs=_MONO),
        }
        labels = {"url": "URL", "username": "User"}

    def __init__(self, *args, **kwargs) -> None:
        """Remember whether the registry already had credentials (edit keeps the secret)."""
        super().__init__(*args, **kwargs)
        self.had_secret = bool(self.instance.pk and self.instance.has_secret)
        self.saved_auth = self.instance.auth

    def clean_url(self) -> str:
        """Normalise the URL to ``host[:port]`` and check its shape."""
        url = normalize_url(self.cleaned_data.get("url", ""))
        if not is_valid_url(url):
            raise forms.ValidationError(
                "Enter a registry host with an optional port, for example ghcr.io."
            )
        # Docker Hub has several names (docker.io, index.docker.io): one registry, stored
        # under its API host.
        same = [url]
        if url in DOCKER_HUB_HOSTS:
            url, same = DOCKER_HUB_URL, list(DOCKER_HUB_HOSTS)
        # Here rather than the model's unique check, whose message names neither the
        # registry nor what to do.
        existing = Registry.objects.filter(url__in=same).exclude(pk=self.instance.pk).first()
        if existing is not None:
            raise forms.ValidationError(
                f"A registry with this URL is already declared ({existing.name}): "
                "edit that one instead."
            )
        return url

    def clean(self) -> dict:
        """Put the encrypted secret on the instance (an empty one on edit keeps the stored one).

        ``Registry.clean()`` then requires the user and the secret, under their fields.
        """
        cleaned = super().clean()
        if cleaned.get("auth") == Registry.Auth.ANONYMOUS:
            cleaned["username"] = ""
            self.instance.set_secret("")
        elif cleaned.get("secret"):
            self.instance.set_secret(cleaned["secret"])
        elif self.had_secret and cleaned.get("url", self.instance.url) != self.instance.url:
            # The stored secret is never sent to a host it was not typed for (test or pull).
            self.add_error("secret", "Type it again when the URL changes.")
        elif self.had_secret and cleaned.get("auth") != self.saved_auth:
            # A password kept as a token (or the reverse) would be sent for what it is not.
            kind = "token" if cleaned.get("auth") == Registry.Auth.TOKEN else "password"
            self.add_error("secret", f"Type the {kind}: the authentication type changed.")
        return cleaned

    def save(self, commit: bool = True) -> Registry:
        """Save; Docker Hub declared again becomes the default registry when none is."""
        registry = self.instance
        if (
            registry.is_docker_hub
            and not Registry.objects.filter(is_default=True).exclude(pk=registry.pk).exists()
        ):
            registry.is_default = True
        return super().save(commit)

    def connection_values(self) -> tuple[str, str, str, str]:
        """Return ``(url, auth, username, secret)`` to test, once the form is valid."""
        data = self.cleaned_data
        return (data["url"], data["auth"], data["username"], self.instance.get_secret())
