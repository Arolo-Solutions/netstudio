"""CPU and memory of a lab container over time, from the daemon stats report."""

from django.db import models

from apps.hosts.models.host_sample import MINUTE


class NodeSample(models.Model):
    """One reading of a running containerlab container of a host.

    ``lab`` and ``node`` are the NetStudio lab and node of the container when it is one of
    theirs; a container of an unmanaged lab has neither and is known by ``lab_name`` and
    ``node_name`` (containerlab names). Downsampled and purged like ``HostSample``.
    """

    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="node_samples")
    lab = models.ForeignKey(
        "labs.Lab",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="node_samples",
        help_text="NetStudio lab of the container; empty for an unmanaged lab.",
    )
    node = models.ForeignKey(
        "labs.Node",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="samples",
        help_text="NetStudio node of the container, when it still exists.",
    )
    lab_name = models.CharField(max_length=128, help_text="containerlab lab name.")
    node_name = models.CharField(max_length=128, help_text="containerlab node name.")
    container_name = models.CharField(max_length=255, blank=True)
    sampled_at = models.DateTimeField(help_text="When NetStudio received the report.")
    period = models.PositiveIntegerField(
        default=MINUTE, help_text="Seconds the row covers: 60, or 300 once downsampled."
    )
    cpu_percent = models.FloatField(
        null=True,
        blank=True,
        help_text="CPU use in percent of one core (as docker stats); empty in the first report.",
    )
    memory_used_bytes = models.BigIntegerField()
    memory_limit_bytes = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "node_samples"
        verbose_name = "node sample"
        verbose_name_plural = "node samples"
        ordering = ["host_id", "sampled_at", "lab_name", "node_name"]
        # Index names keep the prefix of the former metrics app (see HostSample).
        indexes = [
            models.Index(fields=["host", "sampled_at"], name="metrics_nodesample_host_time"),
            models.Index(fields=["lab", "sampled_at"], name="metrics_nodesample_lab_time"),
            models.Index(fields=["period", "sampled_at"], name="metrics_nodesample_compact"),
        ]

    def __str__(self) -> str:
        """Return the container and the time of the sample."""
        return f"Sample of {self.lab_name}/{self.node_name} at {self.sampled_at:%Y-%m-%d %H:%M}"
