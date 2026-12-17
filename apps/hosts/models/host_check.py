"""History of the host checks: one row per heartbeat that changes something."""

from django.db import models

from apps.hosts.facts import HostFacts


class HostCheck(models.Model):
    """A check of a host: whether it was healthy and the facts at that time.

    Written on each heartbeat that changes something, plus one per hour; rows older than
    30 days are purged.
    """

    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="checks")
    ok = models.BooleanField(help_text="False when the host was in error at that time.")
    summary = models.CharField(max_length=255, blank=True)
    facts = models.JSONField(default=dict, blank=True, help_text="Facts and versions, see facts.")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "host_checks"
        verbose_name = "host check"
        verbose_name_plural = "host checks"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["host", "-created_at"], name="hosts_hostcheck_host_time")]

    def __str__(self) -> str:
        """Return the host and the time of the check."""
        return f"Check of {self.host_id} at {self.created_at:%Y-%m-%d %H:%M:%S}"

    @property
    def facts_view(self) -> HostFacts:
        """Return the facts of the check, typed."""
        return HostFacts.from_json(self.facts)
