"""The tar of one volume on its way to another host during a lab move."""

from pathlib import Path

from django.conf import settings
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver


class VolumeArchive(models.Model):
    """One volume of a moving lab, relayed by NetStudio between the two hosts.

    The daemon of the source host uploads the tar in chunks (``volume.export``), the daemon of
    the target host downloads it (``volume.import``). The file lives in the image store under
    ``.volume-moves/`` (served by Caddy like an image archive) and is deleted with the row at
    the end of the move.
    """

    class Status(models.TextChoices):
        """Where the upload stands."""

        RECEIVING = "receiving", "Receiving"
        RECEIVED = "received", "Received"

    operation = models.ForeignKey(
        "operations.Operation", on_delete=models.CASCADE, related_name="volume_archives"
    )
    volume = models.ForeignKey(
        "labs.NodeVolume", on_delete=models.CASCADE, related_name="move_archives"
    )
    source_host = models.ForeignKey(
        "hosts.Host", on_delete=models.CASCADE, related_name="+", help_text="Uploads the tar."
    )
    target_host = models.ForeignKey(
        "hosts.Host", on_delete=models.CASCADE, related_name="+", help_text="Downloads the tar."
    )
    size_bytes = models.BigIntegerField(
        null=True, blank=True, help_text="Size of the tar, given by the source host."
    )
    received_bytes = models.BigIntegerField(default=0)
    chunk_size = models.BigIntegerField(help_text="Largest chunk the server accepts.")
    temp_path = models.CharField(
        max_length=255, blank=True, help_text="File of the tar, relative to IMAGE_STORE."
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RECEIVING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_volume_archives"
        verbose_name = "volume archive"
        verbose_name_plural = "volume archives"
        ordering = ["operation", "id"]

    def __str__(self) -> str:
        return f"archive {self.pk} of volume {self.volume_id}"

    def daemon_state(self) -> dict:
        """The upload state the daemon reads (as ``ImageUpload.daemon_state``)."""
        return {
            "id": self.pk,
            "size_bytes": self.size_bytes,
            "received_bytes": self.received_bytes,
            "chunk_size": self.chunk_size,
            # The daemon ends its upload on "done" (or "verifying"), as for a build archive.
            "status": "receiving" if self.status == self.Status.RECEIVING else "done",
            "status_message": "",
        }


@receiver(post_delete, sender=VolumeArchive)
def _delete_file(sender, instance: VolumeArchive, **kwargs) -> None:
    """Delete the tar with its row, whatever deletes the row (end of a move, a deleted
    operation or lab): no archive is left in the image store."""
    if instance.temp_path:
        (Path(settings.IMAGE_STORE) / instance.temp_path).unlink(missing_ok=True)
