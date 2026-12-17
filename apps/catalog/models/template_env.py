"""Environment variables set on the nodes of a template."""

import re

from django.core.validators import RegexValidator
from django.db import models

#: Shell-compatible variable name.
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")


class TemplateEnv(models.Model):
    """A default environment variable."""

    template = models.ForeignKey("catalog.Template", on_delete=models.CASCADE, related_name="env")
    key = models.CharField(
        max_length=100,
        validators=[RegexValidator(ENV_KEY, "Use letters, digits and underscores.")],
    )
    value = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "template_env"
        verbose_name = "default environment variable"
        verbose_name_plural = "default environment variables"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["template", "key"], name="catalog_templateenv_unique")
        ]

    def __str__(self) -> str:
        """Return ``KEY=value``."""
        return f"{self.key}={self.value}"
