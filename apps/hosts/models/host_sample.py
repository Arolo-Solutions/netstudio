"""CPU, memory and disk of a host over time, from the heartbeat facts."""

from django.db import models

#: Seconds a sample covers: one a minute, then 5-minute averages after 24 h.
MINUTE = 60
FIVE_MINUTES = 300


class HostSample(models.Model):
    """One reading of the resources of a host, kept at most once a minute.

    Written from the facts of the heartbeat (``apps.hosts.metrics.services.samples``). After
    24 h the minute rows are replaced by 5-minute averages (``period`` 300); rows older than
    7 days are deleted (Celery beat, ``compact_samples``).
    """

    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="samples")
    sampled_at = models.DateTimeField(help_text="When NetStudio received the reading.")
    period = models.PositiveIntegerField(
        default=MINUTE, help_text="Seconds the row covers: 60, or 300 once downsampled."
    )
    cpu_percent = models.FloatField(null=True, blank=True, help_text="CPU use, 0-100.")
    memory_used_bytes = models.BigIntegerField(null=True, blank=True)
    memory_total_bytes = models.BigIntegerField(null=True, blank=True)
    disk_used_bytes = models.BigIntegerField(
        null=True, blank=True, help_text="Used space of the disk that holds Docker's data."
    )
    disk_total_bytes = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "host_samples"
        verbose_name = "host sample"
        verbose_name_plural = "host samples"
        ordering = ["host_id", "sampled_at"]
        # The index names keep the prefix of the former metrics app, where the model was first:
        # databases already deployed have these names.
        indexes = [
            models.Index(fields=["host", "sampled_at"], name="metrics_hostsample_host_time"),
            models.Index(fields=["period", "sampled_at"], name="metrics_hostsample_compact"),
        ]

    def __str__(self) -> str:
        """Return the host and the time of the sample."""
        return f"Sample of host {self.host_id} at {self.sampled_at:%Y-%m-%d %H:%M}"
