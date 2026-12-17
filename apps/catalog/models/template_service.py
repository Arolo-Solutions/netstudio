"""Management services of a template: SSH, NETCONF, gNMI, SNMP...

A service is a port of the node that a management tool talks to. Ticked on a node, it gives a port
forward; its ``enable`` commands turn it on in the NOS after the boot, and the daemon checks that it
answers after a start. The free port forwards of the template (``TemplatePortForward``) stay for the
other ports (BGP, a web UI).
"""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


class TemplateService(models.Model):
    """A management service of the nodes of a template, with its port and how to enable it."""

    class Service(models.TextChoices):
        """Management services NetStudio knows (access string, probe)."""

        SSH = "ssh", "SSH"
        NETCONF = "netconf", "NETCONF"
        GNMI = "gnmi", "gNMI"
        SNMP = "snmp", "SNMP"
        RESTCONF = "restconf", "RESTCONF"
        API = "api", "Vendor API"

    class Protocol(models.TextChoices):
        """Transport protocol of the service port."""

        TCP = "tcp", "tcp"
        UDP = "udp", "udp"

    #: Port and protocol proposed when a service is picked in the form; the kind may use another
    #: one (gNMI is 6030 on cEOS), the template says which.
    USUAL_PORTS = {
        Service.SSH: (22, Protocol.TCP),
        Service.NETCONF: (830, Protocol.TCP),
        Service.GNMI: (57400, Protocol.TCP),
        Service.SNMP: (161, Protocol.UDP),
        Service.RESTCONF: (443, Protocol.TCP),
        Service.API: (443, Protocol.TCP),
    }

    template = models.ForeignKey(
        "catalog.Template", on_delete=models.CASCADE, related_name="services"
    )
    service = models.CharField(max_length=10, choices=Service.choices)
    port = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(65535)], help_text="Port on the node."
    )
    protocol = models.CharField(max_length=3, choices=Protocol.choices, default=Protocol.TCP)
    default_on = models.BooleanField(
        default=True, help_text="Ticked on a new node: its port is forwarded."
    )
    enable = models.TextField(
        blank=True,
        help_text="Commands that turn the service on in the NOS, run after the boot; one per "
        "line. Empty: the service is on by default.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "template_services"
        verbose_name = "management service"
        verbose_name_plural = "management services"
        ordering = ["port", "protocol"]
        constraints = [
            models.UniqueConstraint(
                fields=["template", "service"], name="catalog_templateservice_service_unique"
            ),
            models.UniqueConstraint(
                fields=["template", "port", "protocol"], name="catalog_templateservice_port_unique"
            ),
            models.CheckConstraint(
                condition=Q(port__gte=1, port__lte=65535),
                name="catalog_templateservice_port_range",
            ),
        ]

    def __str__(self) -> str:
        """Return ``SSH 22/tcp``."""
        return f"{self.get_service_display()} {self.port}/{self.protocol}"
