"""Git state of one configuration file of a lab.

One row per file (``configs/<node>.cfg``) or per folder (``configs/<node>/``, a multi-file
configuration) found under the lab folder at the base, local or remote commit. Rebuilt after
each fetch, commit, push and pull. The Git status of each node is derived from these and
the latest saved version of the node (``apps.gitsync.services.status``).
"""

from django.db import models


class GitFileState(models.Model):
    """The sha256 of a configuration file at the base, local and remote commits."""

    remote = models.ForeignKey(
        "gitsync.GitRemote", on_delete=models.CASCADE, related_name="file_states"
    )
    node = models.ForeignKey(
        "labs.Node",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="git_file_states",
        help_text="Router or firewall the file belongs to; empty for an unknown name or an app.",
    )
    path = models.CharField(
        max_length=500,
        help_text="Relative to the lab folder: configs/spine1.cfg, or configs/fw1/ for a folder.",
    )
    base_sha256 = models.CharField(max_length=64, blank=True, help_text="At base_head.")
    local_sha256 = models.CharField(max_length=64, blank=True, help_text="In NetStudio's head.")
    remote_sha256 = models.CharField(max_length=64, blank=True, help_text="At remote_head.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "git_file_states"
        verbose_name = "Git file state"
        verbose_name_plural = "Git file states"
        ordering = ["remote", "path"]
        constraints = [
            models.UniqueConstraint(fields=["remote", "path"], name="gitsync_gitfilestate_path"),
        ]

    def __str__(self) -> str:
        """Return ``<lab>: <path>``."""
        return f"{self.remote.lab}: {self.path}"
