"""Volumes proposed when an app node is added."""

import posixpath

from django.core.exceptions import ValidationError
from django.db import models


class TemplateVolume(models.Model):
    """A default Docker volume of an app: a name and the path it is mounted on."""

    template = models.ForeignKey(
        "catalog.Template", on_delete=models.CASCADE, related_name="volumes"
    )
    name = models.SlugField(max_length=63, help_text="data, html... Unique per template.")
    path = models.CharField(
        max_length=255, help_text="Absolute mount path in the container, not /."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "template_volumes"
        verbose_name = "default volume"
        verbose_name_plural = "default volumes"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["template", "name"], name="catalog_templatevolume_name_unique"
            ),
            models.UniqueConstraint(
                fields=["template", "path"], name="catalog_templatevolume_path_unique"
            ),
        ]

    def __str__(self) -> str:
        """Return ``name:path``."""
        return f"{self.name}:{self.path}"

    def clean(self) -> None:
        """Only on app templates, with an absolute path other than ``/``."""
        errors = {}
        if self.template_id and not self.template.is_app:
            errors["template"] = "Only app templates have volumes."
        if self.path and not is_valid_mount_path(self.path):
            errors["path"] = "Enter an absolute path other than /, for example /var/lib/grafana."
        if errors:
            raise ValidationError(errors)


def is_valid_mount_path(path: str) -> bool:
    """Return True for a normalised absolute path other than ``/``, without spaces or ``:``."""
    return (
        path.startswith("/")
        and path != "/"
        and posixpath.normpath(path) == path
        and not any(char in path for char in " :,")
    )
