"""Docker registries NetStudio can pull images from.

Only NetStudio talks to registries: hosts receive images from NetStudio and need no registry
credentials. The password or access token is stored encrypted and never shown back.
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Case, Q, Value, When
from django.utils import timezone

from apps.core import crypto

#: Registry host of Docker Hub, declared by default.
DOCKER_HUB_URL = "registry-1.docker.io"
#: Every spelling of Docker Hub: in references, for skopeo, and the registry API host.
DOCKER_HUB_HOSTS = ("docker.io", "index.docker.io", DOCKER_HUB_URL)

#: Name of the write-only password or token input (``set_secret()``), used for its errors.
SECRET_INPUT = "secret"


class RegistryQuerySet(models.QuerySet):
    """Registries in the order of the pull dialog."""

    def default_first(self) -> RegistryQuerySet:
        """The default registry first, then Docker Hub recognised by its URL (Docker
        Hub is the default even when it was deleted and declared again), then by name."""
        hub_last = Case(When(url__in=DOCKER_HUB_HOSTS, then=Value(0)), default=Value(1))
        return self.alias(hub_last=hub_last).order_by("-is_default", "hub_last", "name")

    def default(self) -> Registry | None:
        """The registry the pull dialog selects first, or None when none is declared."""
        return self.default_first().first()


class Registry(models.Model):
    """A Docker registry (Registry HTTP API v2), anonymous or with credentials."""

    class Auth(models.TextChoices):
        """How NetStudio authenticates to the registry."""

        ANONYMOUS = "anonymous", "Anonymous"
        BASIC = "basic", "User and password"
        TOKEN = "token", "Access token"

    name = models.CharField(max_length=100)
    url = models.CharField(
        max_length=255,
        unique=True,
        help_text="Registry host and optional port, without scheme: ghcr.io, registry:5000.",
    )
    auth = models.CharField(max_length=16, choices=Auth.choices, default=Auth.ANONYMOUS)
    username = models.CharField(max_length=150, blank=True)
    secret_encrypted = models.TextField(
        blank=True,
        help_text="Password or access token, encrypted with FIELD_ENCRYPTION_KEY.",
    )
    is_default = models.BooleanField(
        default=False, help_text="Registry selected first in the pull dialog (Docker Hub)."
    )
    last_test_ok = models.BooleanField(
        null=True, help_text="Result of the last connection test; empty when never tested."
    )
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_test_message = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = RegistryQuerySet.as_manager()

    class Meta:
        db_table = "registries"
        verbose_name = "registry"
        verbose_name_plural = "registries"
        ordering = ["-is_default", "name"]
        # Names keep the prefix of the former images app: the model moved into catalog as a
        # change of Django state only; deployed databases keep these names.
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="images_registry_one_default",
            ),
            models.CheckConstraint(
                condition=~Q(auth="anonymous") | (Q(username="") & Q(secret_encrypted="")),
                name="images_registry_anonymous_no_credentials",
            ),
        ]

    def __str__(self) -> str:
        """Return the registry name."""
        return self.name

    def clean(self) -> None:
        """Require a user and a secret for authenticated registries, none for anonymous ones."""
        if self.auth == self.Auth.ANONYMOUS:
            self.username = ""
            self.secret_encrypted = ""
            return
        errors = {}
        if not self.username:
            errors["username"] = "Required with credentials."
        if not self.secret_encrypted:
            # Keyed on ``secret``, the write-only input of ``set_secret()`` (the registry form
            # field), so the error shows under that field.
            errors[SECRET_INPUT] = "Required with credentials."
        if errors:
            raise ValidationError(errors)

    @property
    def is_docker_hub(self) -> bool:
        """True when the URL is one of the spellings of Docker Hub."""
        return self.url in DOCKER_HUB_HOSTS

    @property
    def has_secret(self) -> bool:
        """True when a password or token is stored."""
        return bool(self.secret_encrypted)

    @property
    def auth_summary(self) -> str:
        """Authentication as shown in the list: ``Anonymous``, ``Token · netstudio-pull``."""
        if self.auth == self.Auth.ANONYMOUS:
            return "Anonymous"
        kind = "Token" if self.auth == self.Auth.TOKEN else "User"
        return f"{kind} · {self.username}"

    def set_secret(self, value: str) -> None:
        """Store ``value`` encrypted (an empty value removes the secret)."""
        self.secret_encrypted = crypto.encrypt(value)

    def get_secret(self) -> str:
        """Return the decrypted secret, for the registry client only (never rendered)."""
        return crypto.decrypt(self.secret_encrypted)

    def record_test(self, ok: bool, message: str) -> None:
        """Save the result of a connection test."""
        self.last_test_ok = ok
        self.last_test_message = message[:255]
        self.last_test_at = timezone.now()
        self.save(update_fields=["last_test_ok", "last_test_message", "last_test_at", "updated_at"])
