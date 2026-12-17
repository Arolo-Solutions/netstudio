"""Images of the library.

One row per stored archive. Pulling an image again creates a **new** row with the same
``reference``; the old row gets ``superseded_by`` and stays until no deployed lab uses it.
A *live* image is one with ``superseded_by IS NULL``. Templates and labs point at images by
``reference``, so a new copy changes nothing for them.
"""

from django.conf import settings
from django.db import models, transaction
from django.db.models import Exists, OuterRef, Q, Subquery


def _short_digest(value: str) -> str:
    """``sha256:`` and the first 12 hex digits of a digest, for lists ("" when empty)."""
    if not value:
        return ""
    algo, _, digest = value.partition(":")
    return f"{algo}:{digest[:12]}" if digest else value[:19]


class ImageQuerySet(models.QuerySet):
    """Queries on images."""

    def live(self) -> ImageQuerySet:
        """Images not replaced by a newer copy (what the library shows)."""
        return self.filter(superseded_by__isnull=True)

    def listed(self) -> ImageQuerySet:
        """Live images as the library lists them: one row per reference.

        A pull of a reference already ready in the library (Pull again, or the same tag pulled
        once more) has its own ``pulling`` row until it ends: that row is not listed, the ready
        copy carries ``pulling_again`` instead, and ``pull_bytes``, the bytes that pull has
        written so far (its ``size_bytes`` while it runs).
        """
        same = self.model.objects.filter(
            reference=OuterRef("reference"), superseded_by__isnull=True
        )
        return (
            self.live()
            .annotate(
                has_ready=Exists(same.filter(status="ready")),
                pulling_again=Exists(same.filter(status="pulling")),
                pull_bytes=Subquery(same.filter(status="pulling").values("size_bytes")[:1]),
            )
            .exclude(status="pulling", has_ready=True)
        )


class Image(models.Model):
    """A container image stored by NetStudio as a ``docker-archive`` file."""

    class Source(models.TextChoices):
        """Where the image came from."""

        UPLOAD = "upload", "Upload"
        REGISTRY = "registry", "Registry"
        BUILD = "build", "Built"

    class Status(models.TextChoices):
        """Whether the archive is in the store."""

        PULLING = "pulling", "Pulling"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    reference = models.CharField(
        max_length=400,
        help_text="repository:tag, set from the two fields on save. Unique among live images.",
    )
    repository = models.CharField(
        max_length=350, help_text="Docker Hub images short (nginx), others with their registry."
    )
    tag = models.CharField(max_length=128)
    image_id = models.CharField(
        max_length=80, blank=True, help_text="Config digest (sha256:...), from the archive."
    )
    manifest_digest = models.CharField(
        max_length=80,
        blank=True,
        help_text="Top-level manifest digest in the registry (registry images only).",
    )
    size_bytes = models.BigIntegerField(default=0)
    source = models.CharField(max_length=16, choices=Source.choices)
    registry = models.ForeignKey(
        "catalog.Registry",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="images",
        help_text="Registry pulled from; empty for uploads and once the registry is deleted.",
    )
    archive_path = models.CharField(
        max_length=255, blank=True, help_text="Archive file, relative to IMAGE_STORE."
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PULLING)
    status_message = models.CharField(
        max_length=255,
        blank=True,
        help_text="Why the pull failed, shown in the library (empty unless failed).",
    )
    vendor = models.CharField(
        max_length=100,
        blank=True,
        help_text="Vendor set by an administrator (Cisco, Nokia...); empty: derived.",
    )
    os_model = models.CharField(
        max_length=100,
        blank=True,
        help_text="OS or model set by an administrator (N9Kv, SR Linux...); empty: derived.",
    )
    update_available = models.BooleanField(default=False)
    remote_digest = models.CharField(
        max_length=80, blank=True, help_text="Digest of the tag in the registry at the last check."
    )
    checked_at = models.DateTimeField(null=True, blank=True)
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="added_images",
    )
    # PROTECT: a newer copy goes only after the copies it replaced (they are removed once no
    # deployed lab uses them); SET_NULL would make an old copy live again beside another one.
    superseded_by = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="supersedes",
        help_text="Newer copy of the same reference; empty for a live image.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ImageQuerySet.as_manager()

    class Meta:
        db_table = "images"
        verbose_name = "image"
        verbose_name_plural = "images"
        ordering = ["reference", "-created_at"]
        # Names keep the prefix of the former images app: the model moved into catalog as a
        # change of Django state only; deployed databases keep these names.
        constraints = [
            # A re-pull runs while the old copy is still live: the uniqueness applies to the
            # ready copies, and supersede() swaps them in one transaction.
            models.UniqueConstraint(
                fields=["reference"],
                condition=Q(superseded_by__isnull=True, status="ready"),
                name="images_image_live_reference_unique",
            ),
            models.CheckConstraint(
                condition=Q(size_bytes__gte=0), name="images_image_size_positive"
            ),
        ]
        indexes = [models.Index(fields=["reference"], name="images_image_reference_idx")]

    def __str__(self) -> str:
        """Return the reference."""
        return self.reference

    def save(self, *args, **kwargs) -> None:
        """Keep ``reference`` equal to ``repository:tag``."""
        self.reference = f"{self.repository}:{self.tag}"
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and {"repository", "tag"} & set(update_fields):
            kwargs["update_fields"] = {*update_fields, "reference"}
        super().save(*args, **kwargs)

    @property
    def pull_progress(self) -> tuple[int, int | None]:
        """``(bytes, percent)`` of the running pull of this row (``listed()`` rows only).

        A first pull counts its own bytes, a pull again those of its ``pulling`` row. The
        percent compares them with the copy in the library; None when there is none (skopeo
        does not give the final size), at most 99 until the pull ends.
        """
        if self.status == self.Status.PULLING:
            return self.size_bytes, None
        done = getattr(self, "pull_bytes", None) or 0
        if not self.size_bytes:
            return done, None
        return done, min(99, done * 100 // self.size_bytes)

    @property
    def is_live(self) -> bool:
        """True when no newer copy replaced this one."""
        return self.superseded_by_id is None

    @property
    def short_id(self) -> str:
        """``sha256:`` and the first 12 hex digits of ``image_id``, for lists."""
        return _short_digest(self.image_id)

    @property
    def short_manifest_digest(self) -> str:
        """``manifest_digest`` shortened like ``short_id``."""
        return _short_digest(self.manifest_digest)

    @property
    def short_remote_digest(self) -> str:
        """``remote_digest`` shortened like ``short_id``."""
        return _short_digest(self.remote_digest)

    def supersede(self, newer: Image) -> None:
        """Make ``newer`` the live copy of this reference and mark it ready."""
        if newer.pk == self.pk or newer.reference != self.reference:
            raise ValueError("An image is superseded by another copy of the same reference")
        with transaction.atomic():
            self.superseded_by = newer
            self.save(update_fields=["superseded_by", "updated_at"])
            newer.status = self.Status.READY
            # The vendor and OS an administrator set follow the reference to the new copy.
            newer.vendor = newer.vendor or self.vendor
            newer.os_model = newer.os_model or self.os_model
            newer.save(update_fields=["status", "vendor", "os_model", "updated_at"])
