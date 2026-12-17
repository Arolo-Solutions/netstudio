"""Git repositories of vrnetlab recipes NetStudio builds images from.

Only NetStudio talks to the Git server: it reads the recipes at a commit with the
``git`` CLI (``apps.gitsync.services.run.run_git``, which this model serves like a lab's
``GitRemote``: same credential fields), and hands the daemon of the build host a ``git archive``
of that commit. Hosts never see the repository credentials.
"""

from django.db import models

from apps.core import crypto


class BuildSource(models.Model):
    """A repository of vrnetlab recipes (``<vendor>/<platform>/Makefile`` and ``docker/``)."""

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
    ref = models.CharField(
        max_length=255, default="master", help_text="Branch or tag the recipes come from."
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
    commit = models.CharField(
        max_length=40, blank=True, help_text="Commit of the ref at the last scan."
    )
    recipes = models.JSONField(
        default=list,
        blank=True,
        help_text="Recipe folders found at ``commit``: ``<vendor>/<platform>`` paths, sorted.",
    )
    scanned_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, help_text="Why the last scan failed.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "image_build_sources"
        verbose_name = "build source"
        verbose_name_plural = "build sources"
        ordering = ["name"]

    def __str__(self) -> str:
        """Return the name."""
        return self.name

    @property
    def git_label(self) -> str:
        """What the git log lines name (``run_git``)."""
        return f"build source {self.pk}"

    @property
    def is_ssh(self) -> bool:
        """True when NetStudio authenticates with an SSH key."""
        return self.auth == self.Auth.SSH_KEY

    @property
    def has_secret(self) -> bool:
        """True when a private key or a token is stored."""
        return bool(self.secret_encrypted)

    @property
    def short_commit(self) -> str:
        """The first 10 hex digits of ``commit``."""
        return self.commit[:10]

    def set_secret(self, value: str) -> None:
        """Store ``value`` encrypted (an empty value removes the secret)."""
        self.secret_encrypted = crypto.encrypt(value)

    def get_secret(self) -> str:
        """Return the decrypted key or token, for ``run_git`` only (never rendered or logged)."""
        return crypto.decrypt(self.secret_encrypted)
