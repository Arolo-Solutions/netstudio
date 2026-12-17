"""NetStudio volumes found on a host with no lab volume behind them."""

from django.db import models


class OrphanVolume(models.Model):
    """A Docker volume labelled ``netstudio.lab`` that no ``NodeVolume`` row owns.

    Rebuilt from each daemon inventory, like ``UnmanagedLab``: a volume no longer listed is
    deleted, one still listed keeps its row (``seen_at`` is when NetStudio first found it).
    Listed on the Volumes tab of the host page, where an administrator can remove it.
    """

    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="orphan_volumes")
    name = models.CharField(max_length=255, help_text="Docker volume name.")
    lab_id = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Lab id of the netstudio.lab label (the lab is gone)."
    )
    size_bytes = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Size counted by Docker; empty when it did not count."
    )
    ref_count = models.IntegerField(
        null=True, blank=True, help_text="Containers using the volume; empty when not counted."
    )
    seen_at = models.DateTimeField(help_text="When NetStudio first found it on the host.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "orphan_volumes"
        verbose_name = "orphan volume"
        verbose_name_plural = "orphan volumes"
        ordering = ["host_id", "name"]
        constraints = [
            models.UniqueConstraint(fields=["host", "name"], name="hosts_orphanvolume_host_name"),
        ]

    def __str__(self) -> str:
        """Return the volume name and the host."""
        return f"Orphan volume {self.name} on host {self.host_id}"
