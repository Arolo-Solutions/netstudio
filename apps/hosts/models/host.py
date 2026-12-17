"""A lab host: a Linux server with Docker that runs the labs through the NetStudio daemon."""

import ipaddress
from datetime import timedelta

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from apps.hosts.facts import HostFacts
from apps.hosts.versions import below_minimum, build_differs, update_available

PORT_MIN = 1024
PORT_MAX = 65535
#: A host is ``offline`` after this long without news from its daemon.
OFFLINE_AFTER = timedelta(seconds=60)
#: Private IPv4 ranges (RFC 1918) a management pool must sit in: Docker bridge subnets.
PRIVATE_POOLS = tuple(
    ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_POOL_FORMAT = "Enter an IPv4 network in CIDR form, for example 172.20.0.0/16."


def mgmt_pool_error(value: str) -> str:
    """Return why ``value`` cannot be a management pool, or ``""``.

    The pool is split into Docker bridge subnets, one per lab: it must be an IPv4 network
    inside a private range (RFC 1918), without host bits.
    """
    value = (value or "").strip()
    try:
        interface = ipaddress.IPv4Interface(value) if "/" in value else None
    except ValueError:
        interface = None
    if interface is None:
        return _POOL_FORMAT
    network = interface.network
    if interface.ip != network.network_address:
        return f"{value} has host bits set. Did you mean {network}?"
    if not any(network.subnet_of(private) for private in PRIVATE_POOLS):
        return (
            f"{network} is not a private range. Use a range inside 10.0.0.0/8, "
            "172.16.0.0/12 or 192.168.0.0/16: each lab gets a Docker bridge subnet from it."
        )
    return ""


class Host(models.Model):
    """A server that runs labs. Registered by an administrator, then reached by its daemon."""

    class Status(models.TextChoices):
        """Host status, computed by ``refresh_status()``."""

        PENDING = "pending", "Pending"
        ONLINE = "online", "Online"
        OFFLINE = "offline", "Offline"
        ERROR = "error", "Error"
        MAINTENANCE = "maintenance", "Maintenance"

    name = models.SlugField(max_length=63, unique=True, help_text="Unique, shown in the lists.")
    description = models.CharField(max_length=255, blank=True)
    address = models.CharField(
        max_length=255, help_text="FQDN or IP of the host, as the daemon reports it."
    )
    public_address = models.CharField(
        max_length=255,
        blank=True,
        help_text="Address shown to users for port forwards, when it differs from ``address``.",
    )
    port_range_start = models.PositiveIntegerField(
        validators=[MinValueValidator(PORT_MIN), MaxValueValidator(PORT_MAX)],
        help_text="First host port available for port forwards.",
    )
    port_range_end = models.PositiveIntegerField(
        validators=[MinValueValidator(PORT_MIN), MaxValueValidator(PORT_MAX)],
        help_text="Last host port available for port forwards.",
    )
    mgmt_pool = models.CharField(
        max_length=43,
        help_text="IPv4 pool (CIDR) split into one management subnet per lab.",
    )
    mgmt_prefix_len = models.PositiveSmallIntegerField(
        default=24,
        validators=[MinValueValidator(8), MaxValueValidator(29)],
        help_text="Prefix length of each lab's management subnet.",
    )
    note = models.TextField(blank=True)
    maintenance = models.BooleanField(
        default=False, help_text="No new deployment starts on the host while it is set."
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        help_text="Computed by refresh_status(), never assigned directly.",
    )
    last_seen_at = models.DateTimeField(null=True, blank=True)
    daemon_version = models.CharField(max_length=32, blank=True)
    docker_version = models.CharField(max_length=32, blank=True)
    clab_version = models.CharField(max_length=32, blank=True)
    facts = models.JSONField(
        default=dict, blank=True, help_text="Last facts reported by the daemon (apps.hosts.facts)."
    )
    inventory_images = models.JSONField(
        default=list,
        blank=True,
        help_text="Images of the last daemon inventory ({reference, id, layers}), to match a"
        " library image added between two inventories.",
    )
    bound_ports = models.JSONField(
        default=list,
        blank=True,
        help_text="Host ports in use of the last daemon inventory ({port, protocol, holder}),"
        " skipped when a port forward gets a host port.",
    )
    docker_networks = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Docker networks of the last daemon inventory ({name, driver, subnet, gateway,"
        " bridge, interfaces, masquerade, containers}), for the external management networks"
        "; null until a daemon reports them.",
    )
    error_message = models.TextField(blank=True)
    # Update of the daemon from NetStudio.
    daemon_job_types = models.JSONField(
        default=list,
        blank=True,
        help_text="Job types of the last heartbeat: daemon.upgrade among them means the daemon"
        " updates itself.",
    )
    daemon_auto_update = models.BooleanField(
        default=True,
        help_text="Queue the update when NetStudio serves another daemon build.",
    )
    daemon_upgrade_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Update asked, waiting for the labs of the host to be idle.",
    )
    daemon_upgrade_auto = models.BooleanField(
        default=False, help_text="The asked update is the automatic one: it waits for sessions too."
    )
    daemon_upgrade_started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The daemon swapped its binary: waiting for a report of the new version.",
    )
    daemon_upgrade_target = models.CharField(
        max_length=64, blank=True, help_text="Version of the last update asked."
    )
    daemon_upgrade_error = models.CharField(
        max_length=500, blank=True, help_text="Why the last update failed; empty once one works."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "hosts"
        verbose_name = "host"
        verbose_name_plural = "hosts"
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(port_range_start__lt=models.F("port_range_end")),
                name="hosts_host_port_range_order",
            ),
            models.CheckConstraint(
                condition=models.Q(port_range_start__gte=PORT_MIN, port_range_end__lte=PORT_MAX),
                name="hosts_host_port_range_bounds",
            ),
        ]

    def __str__(self) -> str:
        """Return the host name."""
        return self.name

    def clean(self) -> None:
        """Check the port range and the management pool."""
        super().clean()
        errors: dict[str, str] = {}
        start, end = self.port_range_start, self.port_range_end
        if start is not None and end is not None and start >= end:
            errors["port_range_end"] = "The end of the range must be greater than the start."
        pool = self.mgmt_network
        if pool_error := mgmt_pool_error(self.mgmt_pool):
            errors["mgmt_pool"] = pool_error
        elif pool is not None and self.mgmt_prefix_len and pool.prefixlen > self.mgmt_prefix_len:
            errors["mgmt_pool"] = (
                f"The pool must be at least a /{self.mgmt_prefix_len}: it is split into "
                f"/{self.mgmt_prefix_len} subnets, one per lab."
            )
        if errors:
            raise ValidationError(errors)

    # Derived values used by the pages.

    @property
    def mgmt_network(self) -> ipaddress.IPv4Network | None:
        """Return the management pool as a network, or None when it is not a valid one."""
        try:
            network = ipaddress.ip_network(self.mgmt_pool or "", strict=True)
        except ValueError:
            return None
        return network if isinstance(network, ipaddress.IPv4Network) else None

    @property
    def mgmt_subnet_count(self) -> int:
        """Return how many lab subnets the pool holds."""
        pool = self.mgmt_network
        if pool is None or pool.prefixlen > self.mgmt_prefix_len:
            return 0
        return 2 ** (self.mgmt_prefix_len - pool.prefixlen)

    def bound_ports_for(self, protocol: str) -> set[int]:
        """Return the ports of ``protocol`` the last inventory reported in use on the host."""
        return {
            item["port"]
            for item in self.bound_ports
            if isinstance(item, dict)
            and item.get("protocol") == protocol
            and isinstance(item.get("port"), int)
        }

    def docker_network(self, name: str) -> dict | None:
        """Return the Docker network ``name`` of the last inventory, or None.

        None also when the daemon never reported the networks (``docker_networks`` null):
        ``docker_networks_known`` tells the two apart.
        """
        for item in self.docker_networks or []:
            if isinstance(item, dict) and item.get("name") == name:
                return item
        return None

    @property
    def docker_networks_known(self) -> bool:
        """True when the daemon reported the Docker networks of the host."""
        return self.docker_networks is not None

    @property
    def port_range(self) -> str:
        """Return the port range as ``start-end``."""
        return f"{self.port_range_start}-{self.port_range_end}"

    @property
    def shown_address(self) -> str:
        """Return the address shown to users for port forwards."""
        return self.public_address or self.address

    @property
    def host_facts(self) -> HostFacts:
        """Return the last reported facts, typed."""
        return HostFacts.from_json(self.facts)

    @property
    def daemon_update_available(self) -> bool:
        """Return True when a newer daemon than the one on the host is available."""
        return update_available(self.daemon_version)

    @property
    def daemon_build_differs(self) -> bool:
        """Return True when the daemon build is not the one NetStudio serves."""
        return build_differs(self.daemon_version)

    @property
    def daemon_self_updates(self) -> bool:
        """Return True when the daemon of the host updates itself (``daemon.upgrade``)."""
        return "daemon.upgrade" in (self.daemon_job_types or [])

    @property
    def daemon_upgrade_state(self) -> str:
        """Return ``queued``, ``updating``, ``failed`` or "" (Update from NetStudio)."""
        if self.daemon_upgrade_started_at:
            return "updating"
        if self.daemon_upgrade_requested_at:
            return "queued"
        if self.daemon_upgrade_error:
            return "failed"
        return ""

    @property
    def daemon_below_minimum(self) -> bool:
        """Return True when the daemon is older than ``DAEMON_MIN_VERSION`` (error)."""
        return below_minimum(self.daemon_version)

    @property
    def active_credential(self):
        """Return the daemon credential when one is issued and not revoked, else None."""
        try:
            credential = self.daemon_credential
        except ObjectDoesNotExist:
            return None
        return None if credential.revoked_at else credential

    @property
    def deployed_lab_count(self) -> int:
        """Return the number of deployed labs.

        A list annotates ``n_deployed_labs`` (``with_lab_counts()``) to avoid one query per
        host; otherwise the labs of the host are counted.
        """
        annotated = self.__dict__.get("n_deployed_labs")
        if annotated is not None:
            return annotated
        from apps.labs.models import Lab

        return self.labs.filter(state__in=Lab.DEPLOYED_STATES).count()

    # Status.

    def compute_status(self, now=None) -> tuple[str, str]:
        """Return the status of the host and its error message, from its current fields.

        ``pending`` if no credential was ever issued, ``maintenance`` if the flag is set,
        ``offline`` if the credential is revoked or the daemon was not seen for a minute,
        ``error`` if Docker is broken, lab isolation cannot work (daemon start-up check)
        or the daemon is below ``DAEMON_MIN_VERSION``, else ``online``.
        """
        now = now or timezone.now()
        try:
            credential = self.daemon_credential
        except ObjectDoesNotExist:
            return self.Status.PENDING, ""
        if self.maintenance:
            return self.Status.MAINTENANCE, ""
        if credential.revoked_at or not self.last_seen_at:
            return self.Status.OFFLINE, ""
        if now - self.last_seen_at > OFFLINE_AFTER:
            return self.Status.OFFLINE, ""
        facts = self.host_facts
        if facts.docker_ok is False:
            return self.Status.ERROR, facts.docker_error or "Docker does not answer on the host."
        if facts.isolation_ok is False:
            reason = facts.isolation_error or "lab isolation cannot be enforced"
            fix = "Fix Docker on the host, then restart the daemon."
            return self.Status.ERROR, f"{reason[:1].upper()}{reason[1:]}. {fix}"
        if below_minimum(self.daemon_version):
            return (
                self.Status.ERROR,
                f"Daemon {self.daemon_version} is older than the minimum version; update it.",
            )
        return self.Status.ONLINE, ""

    def refresh_status(self, now=None, save: bool = True) -> bool:
        """Recompute ``status`` and ``error_message``; return True when either changed."""
        status, message = self.compute_status(now)
        changed = (status, message) != (self.status, self.error_message)
        if changed:
            self.status, self.error_message = status, message
            if save:
                self.save(update_fields=["status", "error_message", "updated_at"])
        return changed
