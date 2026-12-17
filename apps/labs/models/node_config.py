"""A saved configuration version of a node."""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.labs.storage import node_config_storage


class NodeConfig(models.Model):
    """One version of a node configuration: text, or a tar file for binary or multi-file ones.

    Unpinned versions beyond the last 20 of a node are deleted by a nightly task.
    """

    class Origin(models.TextChoices):
        """Where the version comes from."""

        MANUAL = "manual", "Extracted on demand"
        STOP = "stop", "Extracted at stop"
        UPLOAD = "upload", "Uploaded"
        GIT = "git", "Pulled from Git"
        HOST = "host", "Copied from the host"
        IMPORT = "import", "Imported with the lab"
        EDIT = "edit", "Edited in NetStudio"

    node = models.ForeignKey("labs.Node", on_delete=models.CASCADE, related_name="configs")
    version = models.PositiveIntegerField(help_text="Version number, per node, from 1.")
    content = models.TextField(blank=True, help_text="Text configuration.")
    file = models.FileField(
        upload_to="node-configs/",
        storage=node_config_storage,
        blank=True,
        help_text="Tar of a binary or multi-file configuration, instead of the text.",
    )
    sha256 = models.CharField(max_length=64)
    origin = models.CharField(max_length=8, choices=Origin.choices)
    comment = models.CharField(max_length=500, blank=True)
    pinned = models.BooleanField(default=False, help_text="Kept by the nightly retention.")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="node_configs",
    )
    git_commit = models.CharField(
        max_length=40,
        blank=True,
        help_text="Commit that recorded this version, or the commit it was pulled from.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_node_configs"
        verbose_name = "node configuration"
        verbose_name_plural = "node configurations"
        ordering = ["node", "-version"]
        constraints = [
            models.UniqueConstraint(fields=["node", "version"], name="labs_nodeconfig_version"),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="labs_nodeconfig_version_positive"
            ),
        ]

    def __str__(self) -> str:
        """Return ``lab/node v3``."""
        return f"{self.node} v{self.version}"
