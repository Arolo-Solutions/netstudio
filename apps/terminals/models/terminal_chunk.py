"""A numbered piece of the input or output of a terminal session."""

from django.db import models


class TerminalChunk(models.Model):
    """Keystrokes on their way to the daemon, or output on its way to the browser.

    Input chunks are deleted once the daemon wrote them; output chunks are kept up to
    ``TERMINAL_OUTPUT_KEPT_KB`` per session (the browser reads them again after a reload) and
    deleted with the session a little after it ends. Neither is ever logged.
    """

    class Direction(models.TextChoices):
        """Which way the chunk goes."""

        INPUT = "in", "Input"
        OUTPUT = "out", "Output"

    session = models.ForeignKey(
        "terminals.TerminalSession", on_delete=models.CASCADE, related_name="chunks"
    )
    direction = models.CharField(max_length=3, choices=Direction.choices)
    seq = models.PositiveIntegerField(help_text="Number of the chunk in its direction, from 1.")
    data = models.BinaryField()
    size = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "terminal_chunks"
        verbose_name = "terminal chunk"
        verbose_name_plural = "terminal chunks"
        ordering = ["session_id", "direction", "seq"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "direction", "seq"], name="terminals_chunk_seq_unique"
            ),
        ]

    def __str__(self) -> str:
        """Return the direction, the number and the size."""
        return f"{self.direction} #{self.seq} ({self.size} B)"
