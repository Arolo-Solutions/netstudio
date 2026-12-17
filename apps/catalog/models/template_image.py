"""Images a user can pick on a node of a template."""

from django.db import models


class TemplateImage(models.Model):
    """An allowed image, by reference (``repository:tag``), so a re-pull keeps the link."""

    template = models.ForeignKey(
        "catalog.Template", on_delete=models.CASCADE, related_name="images"
    )
    reference = models.CharField(max_length=400, help_text="repository:tag of a library image.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "template_images"
        verbose_name = "allowed image"
        verbose_name_plural = "allowed images"
        ordering = ["reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["template", "reference"], name="catalog_templateimage_unique"
            )
        ]

    def __str__(self) -> str:
        """Return the reference."""
        return self.reference
