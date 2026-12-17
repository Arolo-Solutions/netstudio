"""Image builds from a vrnetlab recipe.

A build is one ``image_build`` operation: NetStudio exports the recipe repository at the
commit (``git archive``), then the daemon of the build host runs job ``image.build``: it fetches
the recipe and the vendor disk image from NetStudio, runs ``make``, ``docker save`` and sends the
archive back in chunks (an ``ImageUpload`` of purpose ``build_output``). Once the archive is
verified the image is in the library with source "Built"; the optional registry push and
template update run last, on the NetStudio side.
"""

from django.conf import settings
from django.db import models


class ImageBuild(models.Model):
    """One build of an image from a recipe and a vendor file."""

    class Status(models.TextChoices):
        """Where the build stands."""

        PREPARING = "preparing", "Preparing"
        BUILDING = "building", "Building"
        FINISHING = "finishing", "Finishing"
        PUBLISHING = "publishing", "Publishing"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    #: Statuses of a build that is not over.
    ACTIVE_STATUSES = (Status.PREPARING, Status.BUILDING, Status.FINISHING, Status.PUBLISHING)
    #: Statuses a build can be cancelled in (before the archive is in the library).
    CANCELLABLE_STATUSES = (Status.PREPARING, Status.BUILDING)

    source = models.ForeignKey(
        "catalog.BuildSource",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="builds",
        help_text="Repository of the recipe; empty once the source is deleted.",
    )
    source_url = models.CharField(
        max_length=500, help_text="URL of the repository when the build was asked for."
    )
    commit = models.CharField(max_length=40, help_text="Commit of the recipe repository.")
    recipe = models.CharField(max_length=255, help_text="Recipe folder: <vendor>/<platform>.")
    kind = models.CharField(
        max_length=64, blank=True, help_text="containerlab kind of the image, from the recipe."
    )
    version = models.CharField(max_length=64)
    target_reference = models.CharField(
        max_length=400, help_text="repository:tag of the image in the library."
    )
    vendor_upload = models.ForeignKey(
        "catalog.ImageUpload",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="vendor_builds",
        help_text="Vendor disk image (or zip) uploaded for the build; empty once removed.",
    )
    vendor_filename = models.CharField(max_length=255)
    vendor_sha256 = models.CharField(max_length=64)
    vendor_size_bytes = models.BigIntegerField()
    disk_filename = models.CharField(
        max_length=255, help_text="Name the Makefile expects the disk image under."
    )
    host = models.ForeignKey(
        "hosts.Host",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_builds",
        help_text="Build host.",
    )
    keep_on_host = models.BooleanField(
        default=False, help_text="Keep the built image in Docker on the build host."
    )
    keep_vendor_file = models.BooleanField(
        default=False, help_text="Keep the vendor file in NetStudio for another build."
    )
    push_registry = models.ForeignKey(
        "catalog.Registry",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pushed_builds",
        help_text="Registry the built image is copied to, if any.",
    )
    push_reference = models.CharField(
        max_length=500, blank=True, help_text="Reference in the registry, without the host."
    )
    pushed_at = models.DateTimeField(null=True, blank=True)
    update_template = models.BooleanField(
        default=False, help_text="Make the image the default of the template of its kind."
    )
    template = models.ForeignKey(
        "catalog.Template",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_builds",
        help_text="Template to update, chosen in the dialog; the one created when none was.",
    )
    operation = models.ForeignKey(
        "operations.Operation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_builds",
    )
    output_upload = models.ForeignKey(
        "catalog.ImageUpload",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="output_builds",
        help_text="Archive the daemon sends back (docker save of the built image).",
    )
    image = models.ForeignKey(
        "catalog.Image",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="builds",
        help_text="Library image the build made.",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PREPARING)
    status_message = models.CharField(
        max_length=500, blank=True, help_text="Why the build failed, or what it did."
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_builds",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "image_builds"
        verbose_name = "image build"
        verbose_name_plural = "image builds"
        ordering = ["-created_at"]
        # Names keep the prefix of the former images app: the model moved into catalog as a
        # change of Django state only; deployed databases keep these names.
        constraints = [
            models.CheckConstraint(
                condition=models.Q(vendor_size_bytes__gt=0),
                name="images_imagebuild_vendor_size_positive",
            ),
        ]

    def __str__(self) -> str:
        """Return the recipe, the target and the status."""
        return f"{self.recipe} -> {self.target_reference} ({self.status})"

    @property
    def is_active(self) -> bool:
        """True while the build is not over."""
        return self.status in self.ACTIVE_STATUSES

    @property
    def short_commit(self) -> str:
        """The first 10 hex digits of the commit."""
        return self.commit[:10]

    @property
    def short_sha256(self) -> str:
        """``sha256:`` and the first 12 hex digits of the vendor file hash."""
        return f"sha256:{self.vendor_sha256[:12]}" if self.vendor_sha256 else ""

    @property
    def pushed_to(self) -> str:
        """The full reference in the registry (``host/repo:tag``), or ""."""
        if not self.push_registry_id or not self.push_reference:
            return ""
        return f"{self.push_registry.url}/{self.push_reference}"
