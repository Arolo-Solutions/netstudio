"""What the gateway snippet holds now: one row, written by
``services.sync``."""

from django.db import models


class GatewayState(models.Model):
    """The last routes snippet Caddy loaded: its generation, time and route hosts, and the error
    of a refused one.

    A single row (pk 1). ``hosts`` lists the gateway names in the file, so a page can tell a
    forward already published from one waiting for the next write.
    """

    generation = models.PositiveIntegerField(default=0, help_text="Writes of the file so far.")
    written_at = models.DateTimeField(null=True, blank=True)
    hosts = models.JSONField(default=list, blank=True, help_text="Gateway names in the file.")
    last_error = models.TextField(
        blank=True, help_text="Why Caddy refused the last routes (empty: loaded)."
    )
    loaded_digest = models.CharField(
        max_length=64, blank=True, help_text="SHA-256 of the snippet Caddy last accepted."
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "gateway_state"
        verbose_name = "gateway state"
        verbose_name_plural = "gateway state"

    def __str__(self) -> str:
        """Return ``generation 3, 12 routes``."""
        return f"generation {self.generation}, {len(self.hosts)} routes"
