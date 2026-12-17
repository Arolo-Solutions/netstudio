"""Port forwards proposed when a node is added."""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


class TemplatePortForward(models.Model):
    """A default port forward: a node port, its protocol and what it is for."""

    class Protocol(models.TextChoices):
        """Transport protocol of the forwarded port."""

        TCP = "tcp", "tcp"
        UDP = "udp", "udp"

    class Web(models.TextChoices):
        """Whether the port is a web app the lab gateway publishes, and its scheme (issue #4).

        Copied to the forward of a new node (``labs.services.forwards.default_web``).
        """

        NONE = "none", "Not a web app"
        HTTP = "http", "HTTP"
        HTTPS = "https", "HTTPS"

    template = models.ForeignKey(
        "catalog.Template", on_delete=models.CASCADE, related_name="port_forwards"
    )
    port = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(65535)], help_text="Port on the node."
    )
    protocol = models.CharField(max_length=3, choices=Protocol.choices, default=Protocol.TCP)
    description = models.CharField(max_length=100, blank=True, help_text="SSH, HTTPS...")
    web = models.CharField(
        max_length=5,
        choices=Web.choices,
        default=Web.NONE,
        help_text="A web app published by the lab gateway, over HTTP or HTTPS (issue #4).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "template_port_forwards"
        verbose_name = "default port forward"
        verbose_name_plural = "default port forwards"
        ordering = ["port", "protocol"]
        constraints = [
            models.UniqueConstraint(
                fields=["template", "port", "protocol"], name="catalog_templateportforward_unique"
            ),
            models.CheckConstraint(
                condition=Q(port__gte=1, port__lte=65535),
                name="catalog_templateportforward_port_range",
            ),
        ]

    def __str__(self) -> str:
        """Return ``22/tcp``."""
        return f"{self.port}/{self.protocol}"
