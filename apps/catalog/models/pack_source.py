"""Git repositories packs are read from, and the versions read from them (provisioning).

Packs are versioned in their own Git. A ``PackSource`` is one repository; ``catalog.Pack`` is
one folder of it (several packs may share a repository), and a ``PackVersion`` is that folder
read at one commit. Only NetStudio talks to the Git server: ``PackSource`` serves
``apps.gitsync.services.run.run_git`` like a lab's ``GitRemote`` (same credential fields).
"""

from django.db import models

from apps.core import crypto


class PackSource(models.Model):
    """A Git repository that holds packs, one folder each (``<folder>/pack.json`` + ``files/``)."""

    class Auth(models.TextChoices):
        """How NetStudio authenticates to the Git server (the values of ``GitRemote.Auth``)."""

        SSH_KEY = "ssh_key", "SSH key"
        HTTPS_TOKEN = "https_token", "HTTPS token"
        NONE = "none", "None"

    name = models.CharField(max_length=100, unique=True)
    url = models.CharField(
        max_length=500,
        help_text="SSH (git@host:group/repo.git, ssh://...) or HTTPS URL of the repository.",
    )
    default_ref = models.CharField(
        max_length=255, default="main", help_text="Branch a pack follows when no version is chosen."
    )
    auth = models.CharField(max_length=16, choices=Auth.choices, default=Auth.HTTPS_TOKEN)
    username = models.CharField(max_length=150, blank=True, help_text="HTTPS user name.")
    secret_encrypted = models.TextField(
        blank=True,
        help_text="SSH private key (OpenSSH) or HTTPS token, encrypted.",
    )
    ssh_public_key = models.TextField(
        blank=True, help_text="OpenSSH public key to add on the repository as a deploy key."
    )
    host_key = models.TextField(
        blank=True, help_text="known_hosts lines of the Git server, kept at the first connection."
    )
    host_key_at = models.DateTimeField(null=True, blank=True, help_text="When host_key was kept.")
    host_key_pending = models.TextField(
        blank=True, help_text="New known_hosts lines seen, waiting for an administrator."
    )
    refs = models.JSONField(
        default=dict,
        blank=True,
        help_text='Last fetch: {"branches": {name: sha}, "tags": {name: sha}}.',
    )
    fetched_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, help_text="Why the last fetch failed.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pack_sources"
        verbose_name = "pack source"
        verbose_name_plural = "pack sources"
        ordering = ["name"]

    def __str__(self) -> str:
        """Return the name."""
        return self.name

    @property
    def git_label(self) -> str:
        """What the git log lines name (``run_git``)."""
        return f"pack source {self.pk}"

    @property
    def is_ssh(self) -> bool:
        """True when NetStudio authenticates with an SSH key."""
        return self.auth == self.Auth.SSH_KEY

    @property
    def has_secret(self) -> bool:
        """True when a private key or a token is stored."""
        return bool(self.secret_encrypted)

    def set_secret(self, value: str) -> None:
        """Store ``value`` encrypted (an empty value removes the secret)."""
        self.secret_encrypted = crypto.encrypt(value)

    def get_secret(self) -> str:
        """Return the decrypted key or token, for ``run_git`` only (never rendered or logged)."""
        return crypto.decrypt(self.secret_encrypted)
