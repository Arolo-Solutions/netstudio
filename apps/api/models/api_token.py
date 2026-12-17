"""A personal API token."""

from django.conf import settings
from django.db import models
from django.utils import timezone


class ApiToken(models.Model):
    """A token a user made to call the public API and the MCP server as themselves.

    Only the SHA-256 of the token is stored (``token_hash``); the token is shown once, at
    creation. ``prefix`` is its first characters, shown in the lists so that a user recognises
    it. A token acts as its user (role and lab shares) narrowed by ``scope``: ``read`` refuses
    every write.
    """

    class Scope(models.TextChoices):
        """What a token may do on top of the access of its user."""

        READ = "read", "Read only"
        WRITE = "write", "Read and write"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens"
    )
    name = models.CharField(max_length=100, help_text="What the token is for, e.g. claude-code.")
    prefix = models.CharField(
        max_length=16, help_text="First characters of the token, shown to recognise it."
    )
    token_hash = models.CharField(max_length=64, unique=True, help_text="SHA-256 of the token.")
    scope = models.CharField(max_length=8, choices=Scope.choices, default=Scope.READ)
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="Empty: never expires (administrators only)."
    )
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.GenericIPAddressField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revoked_api_tokens",
        help_text="Who revoked the token: its user or an administrator.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "api_tokens"
        verbose_name = "API token"
        verbose_name_plural = "API tokens"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["user", "-created_at"], name="api_apitoken_user")]

    def __str__(self) -> str:
        """Return the name and the prefix."""
        return f"{self.name} ({self.prefix}...)"

    def is_expired(self, now=None) -> bool:
        """True once ``expires_at`` is past."""
        now = now or timezone.now()
        return self.expires_at is not None and self.expires_at <= now

    def is_active(self, now=None) -> bool:
        """True while the token authenticates: not revoked, not expired."""
        return self.revoked_at is None and not self.is_expired(now)

    @property
    def can_write(self) -> bool:
        """True for a token of the ``write`` scope."""
        return self.scope == self.Scope.WRITE

    @property
    def status(self) -> str:
        """``active``, ``expired``, ``revoked`` or ``suspended`` (a token that never expires
        whose user is no longer an administrator: refused at authentication)."""
        if self.revoked_at is not None:
            return "revoked"
        if self.is_expired():
            return "expired"
        if self.expires_at is None:
            # Imported here: the labs services import the models of every app.
            from apps.labs.services.access import is_administrator

            if not is_administrator(self.user):
                return "suspended"
        return "active"
