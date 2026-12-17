"""A port forward: a node port published on a port of the lab host."""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


class PortForward(models.Model):
    """Publishes ``node_port/protocol`` of a node on ``host_port`` of the lab host.

    ``host`` is a copy of ``lab.host`` (set on save): it carries the uniqueness of a host port
    across every lab of the host, pending rules included.
    """

    class Protocol(models.TextChoices):
        """Transport protocol."""

        TCP = "tcp", "tcp"
        UDP = "udp", "udp"

    class Status(models.TextChoices):
        """Whether the rule is on the containers."""

        DEPLOYED = "deployed", "Deployed"
        PENDING_ADD = "pending_add", "Pending"
        PENDING_REMOVE = "pending_remove", "Pending removal"

    class Web(models.TextChoices):
        """Whether the node port is a web app the lab gateway publishes (issue #4).

        Same values as ``catalog.TemplatePortForward.Web``, inherited from it on creation.
        """

        NONE = "none", "Not a web app"
        HTTP = "http", "HTTP"
        HTTPS = "https", "HTTPS"

    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="port_forwards")
    node = models.ForeignKey(
        "labs.Node",
        on_delete=models.CASCADE,
        related_name="port_forwards",
        help_text="Deleting a node deletes its rules and frees their host ports.",
    )
    host = models.ForeignKey(
        "hosts.Host",
        on_delete=models.PROTECT,
        related_name="port_forwards",
        editable=False,
        help_text="Copy of the lab host, for the uniqueness of host ports.",
    )
    node_port = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(65535)]
    )
    protocol = models.CharField(max_length=3, choices=Protocol.choices, default=Protocol.TCP)
    host_port = models.PositiveIntegerField(
        validators=[MinValueValidator(1024), MaxValueValidator(65535)],
        help_text="Port on the host, in the host range.",
    )
    description = models.CharField(max_length=100, blank=True, help_text="SSH, Web UI...")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING_ADD)
    web = models.CharField(
        max_length=5,
        choices=Web.choices,
        default=Web.NONE,
        help_text="A web app published by the lab gateway, over HTTP or HTTPS (issue #4).",
    )
    deployed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_port_forwards"
        verbose_name = "port forward"
        verbose_name_plural = "port forwards"
        ordering = ["lab", "node", "node_port", "protocol"]
        constraints = [
            models.UniqueConstraint(
                fields=["host", "host_port", "protocol"], name="labs_portforward_host_port_unique"
            ),
            models.CheckConstraint(
                condition=Q(node_port__gte=1, node_port__lte=65535),
                name="labs_portforward_node_port_range",
            ),
            models.CheckConstraint(
                condition=Q(host_port__gte=1024, host_port__lte=65535),
                name="labs_portforward_host_port_range",
            ),
        ]

    def __str__(self) -> str:
        """Return ``20022 -> spine1:22/tcp``."""
        return f"{self.host_port} -> {self.node.name}:{self.node_port}/{self.protocol}"

    def save(self, *args, **kwargs) -> None:
        """Copy the lab host into ``host`` (a move rewrites it)."""
        self.host_id = self.lab.host_id
        super().save(*args, **kwargs)
