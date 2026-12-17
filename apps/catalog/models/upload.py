"""Image archive uploads in progress.

The browser sends a ``docker save`` archive in chunks of ``chunk_size`` bytes, in order. Each
chunk is written at its offset in ``temp_path`` (under ``IMAGE_STORE/.uploads/``) and
``received_bytes`` moves only once the whole chunk arrived, so a dropped connection resumes from
the last complete chunk. The last chunk sets ``verifying``; ``verify_upload`` reads the name,
tag and image id from the archive, moves it to the store and creates the ``Image``.
"""

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class ImageUpload(models.Model):
    """A file being uploaded, verified, or the result of that upload.

    Most uploads are image archives (``archive``). A build also uploads the
    vendor disk image through the same protocol (``vendor_file``: verified by its SHA-256 only,
    kept under ``.uploads/`` for the build), and the daemon of the build host sends the built
    archive back as a ``build_output`` upload, verified like an archive.
    """

    class Purpose(models.TextChoices):
        """What the uploaded file is for."""

        ARCHIVE = "archive", "Image archive"
        VENDOR_FILE = "vendor_file", "Vendor file of a build"
        BUILD_OUTPUT = "build_output", "Archive of a build"

    class Status(models.TextChoices):
        """Where the upload stands."""

        RECEIVING = "receiving", "Receiving"
        VERIFYING = "verifying", "Verifying"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    filename = models.CharField(max_length=255, help_text="Name of the file in the browser.")
    size_bytes = models.BigIntegerField(help_text="Size of the whole archive.")
    received_bytes = models.BigIntegerField(
        default=0, help_text="Bytes received in complete chunks: the next chunk starts here."
    )
    chunk_size = models.BigIntegerField(help_text="Largest chunk the server accepts.")
    temp_path = models.CharField(
        max_length=255, help_text="Partial archive, relative to IMAGE_STORE."
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RECEIVING)
    purpose = models.CharField(max_length=16, choices=Purpose.choices, default=Purpose.ARCHIVE)
    sha256 = models.CharField(
        max_length=64, blank=True, help_text="SHA-256 of a verified vendor file (hex)."
    )
    status_message = models.CharField(
        max_length=255, blank=True, help_text="Why the upload failed (empty unless failed)."
    )
    image = models.ForeignKey(
        "catalog.Image",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="uploads",
        help_text="Image created (or found identical in the library) once verified.",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_uploads",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "image_uploads"
        verbose_name = "image upload"
        verbose_name_plural = "image uploads"
        ordering = ["-created_at"]
        # Names keep the prefix of the former images app: the model moved into catalog as a
        # change of Django state only; deployed databases keep these names.
        constraints = [
            models.CheckConstraint(
                condition=Q(received_bytes__gte=0) & Q(received_bytes__lte=F("size_bytes")),
                name="images_imageupload_received_in_range",
            ),
            models.CheckConstraint(
                condition=Q(size_bytes__gt=0) & Q(chunk_size__gt=0),
                name="images_imageupload_sizes_positive",
            ),
        ]

    def __str__(self) -> str:
        """Return the file name and the status."""
        return f"{self.filename} ({self.status})"

    @property
    def percent(self) -> int:
        """Share of the archive received, 0 to 100."""
        return min(100, self.received_bytes * 100 // self.size_bytes) if self.size_bytes else 0

    def as_state(self) -> dict:
        """The upload as the uploader sees it (no server path)."""
        return {
            "id": self.pk,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "received_bytes": self.received_bytes,
            "chunk_size": self.chunk_size,
            "status": self.status,
            "status_message": self.status_message,
            "purpose": self.purpose,
            "sha256": self.sha256,
            "image": self.image.reference if self.image_id else None,
            # The archive held the image already in the library: nothing was added.
            "already_in_library": bool(self.image_id and self.image.created_at < self.created_at),
        }

    def daemon_state(self) -> dict:
        """The upload as the daemon of a build host sees it (``/daemon/v1/builds/<id>/archive``)."""
        return {
            "id": self.pk,
            "size_bytes": self.size_bytes,
            "received_bytes": self.received_bytes,
            "chunk_size": self.chunk_size,
            "status": self.status,
            "status_message": self.status_message,
        }
