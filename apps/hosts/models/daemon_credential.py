"""The credential of a host's daemon, issued when an enrollment token is exchanged."""

from django.db import models


class DaemonCredential(models.Model):
    """Secret used by the daemon in ``Authorization: Bearer <daemon-id>.<secret>``.

    Only the SHA-256 hash of the secret is stored. Revoking it answers 401 to every
    daemon call; the host then needs a new installation.
    """

    host = models.OneToOneField(
        "hosts.Host", on_delete=models.CASCADE, related_name="daemon_credential"
    )
    secret_hash = models.CharField(max_length=64, unique=True, help_text="SHA-256, hex.")
    issued_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "daemon_credentials"
        verbose_name = "daemon credential"
        verbose_name_plural = "daemon credentials"
        ordering = ["-issued_at"]

    def __str__(self) -> str:
        """Return the host and the state of the credential."""
        state = "revoked" if self.revoked_at else "active"
        return f"Daemon credential of {self.host_id} ({state})"
