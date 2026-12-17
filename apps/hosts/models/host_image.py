"""Images present on a host, from the daemon inventory and image jobs."""

from django.db import models


class HostImage(models.Model):
    """Whether one image of the library is loaded in Docker on one host.

    Written by the daemon inventory (every 5 min and on demand) and by the results of the
    ``images.ensure`` and ``images.remove`` jobs. The daemon recognises an image by its
    reference plus its layers, so a superseded copy and the live copy of the same
    reference have their own rows.
    """

    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="host_images")
    image = models.ForeignKey("catalog.Image", on_delete=models.CASCADE, related_name="host_images")
    present = models.BooleanField(default=False, help_text="Loaded in Docker on the host.")
    loaded_at = models.DateTimeField(
        null=True, blank=True, help_text="When NetStudio first saw it on the host."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "host_images"
        verbose_name = "host image"
        verbose_name_plural = "host images"
        ordering = ["host_id", "image_id"]
        constraints = [
            models.UniqueConstraint(fields=["host", "image"], name="hosts_hostimage_host_image"),
        ]

    def __str__(self) -> str:
        """Return the image, the host and whether it is there."""
        where = "on" if self.present else "not on"
        return f"Image {self.image_id} {where} host {self.host_id}"
