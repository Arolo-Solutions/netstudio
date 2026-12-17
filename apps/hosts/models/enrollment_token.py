"""One-time enrollment tokens that a daemon exchanges for its credential."""

from datetime import timedelta

from django.db import models
from django.utils import timezone

#: An enrollment token is valid this long.
TOKEN_LIFETIME = timedelta(hours=24)


class EnrollmentToken(models.Model):
    """A token of the install command. Only its SHA-256 hash is stored."""

    host = models.ForeignKey(
        "hosts.Host", on_delete=models.CASCADE, related_name="enrollment_tokens"
    )
    token_hash = models.CharField(max_length=64, unique=True, help_text="SHA-256, hex.")
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(
        null=True, blank=True, help_text="Set when a newer token replaces it, or on revoke."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "enrollment_tokens"
        verbose_name = "enrollment token"
        verbose_name_plural = "enrollment tokens"
        ordering = ["-created_at"]
        constraints = [
            # One active token per host: creating one revokes the previous one.
            models.UniqueConstraint(
                fields=["host"],
                condition=models.Q(used_at__isnull=True, revoked_at__isnull=True),
                name="hosts_enrollmenttoken_one_active",
            ),
        ]

    def __str__(self) -> str:
        """Return the host and the expiry."""
        return f"Enrollment token of {self.host_id}, expires {self.expires_at:%Y-%m-%d %H:%M}"

    def is_valid(self, now=None) -> bool:
        """Return True when the token can still be exchanged: not used, revoked or expired."""
        now = now or timezone.now()
        return self.used_at is None and self.revoked_at is None and now < self.expires_at
