"""The Git repository linked to a lab.

Only NetStudio talks to the Git server; hosts never do. The SSH private key or the HTTPS token
is stored encrypted and never shown back; the SSH public key is shown, to add on the
repository as a deploy key.
"""

from django.conf import settings
from django.db import models

from apps.core import crypto


class GitRemote(models.Model):
    """The repository, branch and folder of a lab, its credentials and its last known state."""

    class Auth(models.TextChoices):
        """How NetStudio authenticates to the Git server."""

        SSH_KEY = "ssh_key", "SSH key"
        HTTPS_TOKEN = "https_token", "HTTPS token"
        NONE = "none", "None"

    lab = models.OneToOneField("labs.Lab", on_delete=models.CASCADE, related_name="git_remote")
    url = models.CharField(
        max_length=500,
        help_text="SSH (git@host:group/repo.git, ssh://...) or HTTPS URL of the repository.",
    )
    branch = models.CharField(max_length=255, default="main")
    folder = models.CharField(
        max_length=255,
        blank=True,
        help_text="Folder of the lab in the repository, by default its name; empty: the root.",
    )
    auth = models.CharField(max_length=16, choices=Auth.choices, default=Auth.SSH_KEY)
    username = models.CharField(max_length=150, blank=True, help_text="HTTPS user name.")
    secret_encrypted = models.TextField(
        blank=True,
        help_text="SSH private key (OpenSSH) or HTTPS token, encrypted.",
    )
    ssh_public_key = models.TextField(blank=True, help_text="OpenSSH public key of the lab.")
    host_key = models.TextField(
        blank=True, help_text="known_hosts lines of the Git server, kept at the first connection."
    )
    host_key_at = models.DateTimeField(null=True, blank=True, help_text="When host_key was kept.")
    host_key_pending = models.TextField(
        blank=True, help_text="New known_hosts lines seen, waiting for a user to accept them."
    )
    can_push = models.BooleanField(
        null=True, help_text="Write access, from the last connection test; empty when untested."
    )
    last_test_at = models.DateTimeField(null=True, blank=True)
    remote_head = models.CharField(
        max_length=40, blank=True, help_text="Commit of the branch at the last fetch."
    )
    base_head = models.CharField(
        max_length=40, blank=True, help_text="Commit of the last pull or push: the common base."
    )
    pull_from = models.CharField(
        max_length=40,
        blank=True,
        help_text=(
            "HEAD of the working copy before the pull in progress moved it ('unborn' for no "
            "commit); empty when no pull runs. Left set, the pull was interrupted."
        ),
    )
    ahead = models.PositiveIntegerField(default=0, help_text="Commits not pushed.")
    behind = models.PositiveIntegerField(
        default=0, help_text="Commits of the repository touching the folder, not pulled yet."
    )
    last_fetch_at = models.DateTimeField(null=True, blank=True)
    last_pull_at = models.DateTimeField(null=True, blank=True)
    last_pull_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    last_push_at = models.DateTimeField(null=True, blank=True)
    last_push_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    last_error = models.TextField(blank=True, help_text="Why the last Git operation failed.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "git_remotes"
        verbose_name = "Git repository"
        verbose_name_plural = "Git repositories"
        ordering = ["lab"]

    def __str__(self) -> str:
        """Return ``<lab>: <url> <branch>``."""
        return f"{self.lab}: {self.url} {self.branch}"

    @property
    def git_label(self) -> str:
        """What the git log lines name: ``lab <id>`` (``run_git`` also serves build sources)."""
        return f"lab {self.lab_id}"

    @property
    def prefix(self) -> str:
        """Prefix of the lab files in the repository: ``<folder>/``, or "" at the root."""
        return f"{self.folder}/" if self.folder else ""

    @property
    def shown_folder(self) -> str:
        """The folder as the pages show it: ``<folder>/``, or ``/`` (root of the repository)."""
        return self.prefix or "/"

    @property
    def pathspecs(self) -> list[str]:
        """Paths of the lab in the repository, for ``git add``, ``log`` and ``diff``.

        The folder; at the root, only what NetStudio writes there (``configs/``, ``files/``
        and the ``.clab.yml`` of the lab), never the other files of the repository.
        """
        if self.folder:
            return [self.folder]
        return ["configs", "files", f"{self.lab.name}.clab.yml"]

    @property
    def sparse_dirs(self) -> list[str]:
        """Folders of the sparse checkout (cone mode also checks out the root files)."""
        return [self.folder] if self.folder else ["configs", "files"]

    @property
    def is_ssh(self) -> bool:
        """True when NetStudio authenticates with the SSH key of the lab."""
        return self.auth == self.Auth.SSH_KEY

    @property
    def read_only(self) -> bool:
        """True when the last connection test found read-only access (never when untested)."""
        return self.can_push is False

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
