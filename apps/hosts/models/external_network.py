"""An external management network of a host: a Docker network a lab may use.

The administrator of the host prepares it (admin guide): a Docker bridge network whose bridge
has a host interface as a port, so that the lab nodes share one L2 segment with machines
outside NetStudio (routers, the real gateway, a VPN). NetStudio never creates, isolates or
removes it; several labs may use it at once.
"""

import ipaddress

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models

#: A Docker network name: letters, digits, ``_``, ``.`` and ``-``, starting with a letter or
#: a digit (Docker's rule).
DOCKER_NETWORK_VALIDATOR = RegexValidator(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]*\Z",
    "Use the name of the Docker network: letters, digits, _ . and -.",
    code="invalid_docker_network",
)


def ipv4_network(value: str) -> ipaddress.IPv4Network | None:
    """Return ``value`` as an IPv4 network without host bits, or None."""
    try:
        network = ipaddress.ip_network((value or "").strip(), strict=True)
    except ValueError:
        return None
    return network if isinstance(network, ipaddress.IPv4Network) else None


class HostExternalNetwork(models.Model):
    """A Docker network of the host, bridged to the outside, offered to its labs."""

    host = models.ForeignKey(
        "hosts.Host", on_delete=models.CASCADE, related_name="external_networks"
    )
    docker_network = models.CharField(
        max_length=128,
        validators=[DOCKER_NETWORK_VALIDATOR],
        help_text="Name of the existing Docker network on the host, for example clab-devmgmt.",
    )
    subnet = models.CharField(
        max_length=43, help_text="IPv4 subnet of the network (CIDR), for example 172.31.0.0/24."
    )
    gateway = models.GenericIPAddressField(
        protocol="IPv4",
        help_text="Router of the segment the nodes use as their gateway, for example"
        " 172.31.0.254. Never given to a node.",
    )
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "host_external_networks"
        verbose_name = "external management network"
        verbose_name_plural = "external management networks"
        ordering = ["host_id", "docker_network"]
        constraints = [
            models.UniqueConstraint(
                fields=["host", "docker_network"], name="hosts_externalnetwork_host_name"
            ),
        ]

    def __str__(self) -> str:
        """Return the Docker network name."""
        return self.docker_network

    @property
    def network(self) -> ipaddress.IPv4Network | None:
        """Return the subnet as a network, or None when it is not a valid one."""
        return ipv4_network(self.subnet)

    @property
    def label(self) -> str:
        """Return how a choice list shows it: ``External: clab-devmgmt (172.31.0.0/24)``."""
        return f"External: {self.docker_network} ({self.subnet})"

    def clean(self) -> None:
        """Check the subnet and the gateway, the subnet against the labs of the host."""
        super().clean()
        errors: dict[str, str] = {}
        network = self.network
        if network is None:
            errors["subnet"] = (
                "Enter an IPv4 network in CIDR form without host bits, for example 172.31.0.0/24."
            )
        elif network.prefixlen > 30:
            errors["subnet"] = "The subnet must hold some nodes: a /30 at most."
        if network is not None and self.gateway:
            try:
                gateway = ipaddress.IPv4Address(self.gateway)
            except ValueError:
                gateway = None
            if gateway is not None and (
                gateway not in network
                or gateway in (network.network_address, network.broadcast_address)
            ):
                errors["gateway"] = f"The gateway must be a host address of {network}."
        clash = (
            self.overlapping_lab(network)
            if network is not None and self.host_id and "subnet" not in errors
            else ""
        )
        if clash:
            errors["subnet"] = clash
        if errors:
            raise ValidationError(errors)

    def overlapping_lab(self, network: ipaddress.IPv4Network) -> str:
        """Return why ``network`` clashes with the subnet of an isolated lab of the host."""
        from apps.labs.models import Lab

        labs = Lab.objects.filter(host_id=self.host_id, mgmt_external__isnull=True).exclude(
            mgmt_subnet=""
        )
        for name, value in labs.values_list("name", "mgmt_subnet"):
            other = ipv4_network(value)
            if other is not None and other.overlaps(network):
                return f"{network} overlaps {value}, the management subnet of lab {name}."
        return ""
