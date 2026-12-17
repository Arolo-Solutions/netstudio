"""A node of a lab, created from a template.

The node keeps its own copy of the template defaults (image, CPU, memory, environment) taken
when it was added: editing the template later does not change existing nodes.
Runtime fields (``container_id``, ``runtime_state``, ``runtime_seen_at``) come from the daemon,
and so do the readiness fields: the Docker health of the container
(``health``, ``health_since``) and the SSH probe of its management address (``ssh_ready``,
``ssh_checked_at``).
"""

import json

from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q

from apps.core import crypto

#: Letters, digits and ``-``: containerlab puts the node name in the container name.
NODE_NAME_VALIDATOR = RegexValidator(
    r"^[A-Za-z0-9-]+\Z", "Use letters, digits and - only.", code="invalid_node_name"
)


class NodeQuerySet(models.QuerySet):
    """Queries on nodes."""

    def with_configs(self) -> NodeQuerySet:
        """Nodes that have saved configurations: every router and firewall, not apps.

        Mirrors ``Template.keeps_configs``. A kind without extraction (``cisco_xrd``) is
        included: its versions come from an upload, an Import, Manage or Git.
        """
        return self.exclude(template__category="app")


class Node(models.Model):
    """A router, firewall or app of a lab."""

    class StartupChoice(models.TextChoices):
        """Configuration the node starts with."""

        LATEST = "latest", "Latest saved version"
        VERSION = "version", "A chosen version"
        TEMPLATE = "template", "Template default"

    class MgmtMode(models.TextChoices):
        """How the management address is chosen."""

        AUTO = "auto", "Automatic"
        FIXED = "fixed", "Fixed"

    class RuntimeState(models.TextChoices):
        """Container state reported by the daemon."""

        RUNNING = "running", "Running"
        EXITED = "exited", "Exited"
        PAUSED = "paused", "Paused"
        CREATED = "created", "Created"
        UNKNOWN = "unknown", "Unknown"

    class Health(models.TextChoices):
        """Docker healthcheck status of the running container."""

        NONE = "", "No healthcheck"
        STARTING = "starting", "Starting"
        HEALTHY = "healthy", "Healthy"
        UNHEALTHY = "unhealthy", "Unhealthy"

    #: Health statuses of a node still booting: shown "Booting" while it runs.
    BOOTING_HEALTH = frozenset({Health.STARTING, Health.UNHEALTHY})

    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="nodes")
    name = models.CharField(
        max_length=63, validators=[NODE_NAME_VALIDATOR], help_text="Unique in the lab."
    )
    template = models.ForeignKey(
        "catalog.Template",
        on_delete=models.PROTECT,
        related_name="nodes",
        help_text="A template used by a node cannot be deleted, only disabled.",
    )
    image_reference = models.CharField(
        max_length=400, help_text="Image reference (repository:tag), not an Image row."
    )
    stack = models.ForeignKey(
        "labs.LabStack",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="members",
        help_text="Stack instance the node is a member of; deleting it deletes its members.",
    )
    stack_member = models.CharField(
        max_length=30, blank=True, help_text="Member name in the stack definition (db)."
    )
    label = models.CharField(max_length=100, blank=True, help_text="Shown on the map.")
    icon = models.CharField(
        max_length=110,
        blank=True,
        help_text="NetMap icon of the node on the map and in the studio: a built-in type or "
        "tpl-<slug> (a template custom icon); empty: the template icon.",
    )
    cpu = models.DecimalField(max_digits=5, decimal_places=2, help_text="CPU limit, in vCPU.")
    memory_mb = models.PositiveIntegerField(help_text="Memory limit, in MB.")
    env = models.JSONField(default=dict, blank=True, help_text="Environment variables.")
    exec = models.JSONField(
        default=list,
        blank=True,
        help_text="Commands containerlab runs in the node once it is up (exec:), in order.",
    )
    # containerlab node parameters (Advanced section of the studio). An empty
    # ``clab_type``, credentials or license means "the template default".
    clab_type = models.CharField(
        max_length=100,
        blank=True,
        help_text="containerlab type: (ixr-d2l, autonomous...); empty: the template default.",
    )
    credentials_username = models.CharField(
        max_length=100, blank=True, help_text="Login override; empty: the template default."
    )
    credentials_password_encrypted = models.TextField(
        blank=True, help_text="Password of the login override, encrypted."
    )
    license_encrypted = models.TextField(
        blank=True, help_text="License file override, encrypted; empty: the template license."
    )
    license_filename = models.CharField(
        max_length=255, blank=True, help_text="Name of the uploaded license file, for display."
    )
    provision_state_encrypted = models.TextField(
        blank=True,
        help_text="JSON of what the provisioning of the node kept (a template section of a pack:"
        " the API token of a firewall), encrypted. Never shown nor exported.",
    )
    entrypoint = models.CharField(
        max_length=1000, blank=True, help_text="entrypoint: (shell form)."
    )
    cmd = models.CharField(max_length=1000, blank=True, help_text="cmd: (shell form).")
    startup_delay = models.PositiveIntegerField(
        default=0, help_text="Seconds containerlab waits before creating the node (startup-delay:)."
    )
    stages = models.JSONField(
        default=dict,
        blank=True,
        help_text="stages: of the node, wait-for only: {stage: {wait-for: [{node, stage}]}}.",
    )
    enforce_startup_config = models.BooleanField(
        default=False, help_text="enforce-startup-config: (also set when a version is chosen)."
    )
    suppress_startup_config = models.BooleanField(
        default=False, help_text="suppress-startup-config: the node boots without one (ZTP)."
    )
    advanced = models.JSONField(
        default=dict,
        blank=True,
        help_text="Other containerlab keys of the allow-list (labs.services.node_options).",
    )
    startup_choice = models.CharField(
        max_length=8, choices=StartupChoice.choices, default=StartupChoice.LATEST
    )
    startup_version = models.ForeignKey(
        "labs.NodeConfig",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Saved version to start with, when the startup choice is a version.",
    )
    mgmt_on = models.BooleanField(
        default=True, help_text="On the management network. Always on for routers and firewalls."
    )
    mgmt_mode = models.CharField(max_length=5, choices=MgmtMode.choices, default=MgmtMode.AUTO)
    mgmt_ipv4 = models.GenericIPAddressField(
        protocol="IPv4",
        null=True,
        blank=True,
        help_text="Management address: fixed by the user or kept from the last allocation.",
    )
    x = models.FloatField(default=0, help_text="Canvas position.")
    y = models.FloatField(default=0, help_text="Canvas position.")
    container_id = models.CharField(max_length=64, blank=True)
    runtime_state = models.CharField(
        max_length=8, choices=RuntimeState.choices, default=RuntimeState.UNKNOWN
    )
    runtime_seen_at = models.DateTimeField(null=True, blank=True)
    health = models.CharField(
        max_length=9,
        choices=Health.choices,
        blank=True,
        default=Health.NONE,
        help_text="Docker healthcheck of the running container; empty without one.",
    )
    health_since = models.DateTimeField(
        null=True, blank=True, help_text="When NetStudio first saw the current health."
    )
    ssh_ready = models.BooleanField(
        null=True,
        blank=True,
        help_text="Port 22 of the management address answered SSH; null when not probed.",
    )
    ssh_checked_at = models.DateTimeField(
        null=True, blank=True, help_text="When the daemon last probed SSH."
    )
    service_ports = models.JSONField(
        default=dict,
        blank=True,
        help_text="TCP check of each forwarded node port on the management address "
        '("57400/tcp": true), with the SSH probe; empty when not probed.',
    )
    user_stopped = models.BooleanField(
        default=False,
        help_text="Stopped from NetStudio (Stop node): its exited container is expected,"
        " not a crash; cleared once the node runs again or has no container.",
    )
    deployed_config_sha256 = models.CharField(
        max_length=64,
        blank=True,
        help_text="sha256 of the startup file written on the host at the last deploy or restart"
        " (configs/<node>.cfg); empty when the node got none.",
    )
    deployed_config_version = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Saved version that file was, empty for the template default or none.",
    )
    deployed_config_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the startup file was written; empty when NetStudio did not record it.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = NodeQuerySet.as_manager()

    class Meta:
        db_table = "lab_nodes"
        verbose_name = "node"
        verbose_name_plural = "nodes"
        ordering = ["lab", "name"]
        constraints = [
            models.UniqueConstraint(fields=["lab", "name"], name="labs_node_name_unique"),
            models.UniqueConstraint(
                fields=["lab", "mgmt_ipv4"],
                condition=Q(mgmt_ipv4__isnull=False),
                name="labs_node_mgmt_ipv4_unique",
            ),
            models.CheckConstraint(condition=Q(cpu__gt=0), name="labs_node_cpu_positive"),
            models.CheckConstraint(condition=Q(memory_mb__gt=0), name="labs_node_memory_positive"),
            models.CheckConstraint(
                condition=Q(stack__isnull=True, stack_member="")
                | Q(stack__isnull=False) & ~Q(stack_member=""),
                name="labs_node_stack_member",
            ),
        ]

    def __str__(self) -> str:
        """Return ``lab/node``."""
        return f"{self.lab}/{self.name}"

    def save(self, *args, **kwargs) -> None:
        """Keep routers and firewalls on the management network."""
        if not self.is_app:
            self.mgmt_on = True
        super().save(*args, **kwargs)

    def service_states(self) -> list[dict]:
        """Return the management services of the template this node forwards, with their check:
        ``{"label", "port", "protocol", "state"}``, state ``ok``, ``down`` (the port did
        not accept a connection) or ``unchecked`` (UDP, or not probed yet). SSH is left out:
        the SSH probe shows it next to them. Reads ``template.services`` and
        ``port_forwards``: prefetch them for a list of nodes.
        """
        forwarded = {
            (rule.node_port, rule.protocol)
            for rule in self.port_forwards.all()
            if rule.status != "pending_remove"
        }
        states = []
        for item in self.template.services.all():
            if item.service == "ssh" or (item.port, item.protocol) not in forwarded:
                continue
            answered = (self.service_ports or {}).get(f"{item.port}/{item.protocol}")
            state = "unchecked" if answered is None else ("ok" if answered else "down")
            states.append(
                {
                    "label": item.get_service_display(),
                    "port": item.port,
                    "protocol": item.protocol,
                    "state": state,
                }
            )
        return states

    @property
    def is_held_stopped(self) -> bool:
        """True when the node was stopped from NetStudio and its container is still exited."""
        return self.user_stopped and self.runtime_state == self.RuntimeState.EXITED

    @property
    def is_down(self) -> bool:
        """True when the node does not run and nobody asked for it: the lab is degraded."""
        return self.runtime_state != self.RuntimeState.RUNNING and not self.is_held_stopped

    @property
    def is_booting(self) -> bool:
        """True while the container runs and its health is starting or unhealthy."""
        return (
            self.runtime_state == self.RuntimeState.RUNNING and self.health in self.BOOTING_HEALTH
        )

    @property
    def ssh_waiting(self) -> bool:
        """True when a running router or firewall was probed and did not answer SSH.

        Apps are probed too, but many have no SSH: for them a silent port 22 means nothing.
        """
        return (
            self.runtime_state == self.RuntimeState.RUNNING
            and self.ssh_ready is False
            and not self.is_app
        )

    @property
    def is_ready(self) -> bool:
        """True when the node runs, is not booting, and answers SSH when it should."""
        return (
            self.runtime_state == self.RuntimeState.RUNNING
            and not self.is_booting
            and not self.ssh_waiting
        )

    @property
    def display_state(self) -> str:
        """The state the pages show: ``stopped``, ``booting``, ``ready`` or the runtime state.

        ``ready`` needs a sign beyond a running container: SSH answered, or a healthy Docker
        healthcheck. A running node without either (no probe, no healthcheck, older daemon)
        stays ``running``.
        """
        if self.is_held_stopped:
            return "stopped"
        if self.is_booting:
            return "booting"
        if self.is_ready and (self.ssh_ready or self.health == self.Health.HEALTHY):
            return "ready"
        return self.runtime_state

    @property
    def is_app(self) -> bool:
        """True for a node made from an ``app`` template."""
        return self.template.is_app

    @property
    def login_hint(self) -> str:
        """The login shown to users: the node credentials, else the template login hint."""
        if self.credentials_username:
            password = self.credentials_password
            return (
                f"{self.credentials_username} / {password}"
                if password
                else (self.credentials_username)
            )
        return self.template.login_hint

    @property
    def has_license(self) -> bool:
        """True when the node has its own license file."""
        return bool(self.license_encrypted)

    def set_license(self, content: str, filename: str) -> None:
        """Store the license override ``content`` encrypted (an empty content removes it)."""
        self.license_encrypted = crypto.encrypt(content)
        self.license_filename = filename if content else ""

    def get_license(self) -> str:
        """Return the decrypted license override, for the node start only (never rendered)."""
        return crypto.decrypt(self.license_encrypted)

    def get_provision_state(self) -> dict[str, str]:
        """Return the values the provisioning of the node kept, decrypted (never rendered)."""
        text = crypto.decrypt(self.provision_state_encrypted)
        return json.loads(text) if text else {}

    def set_provision_state(self, values: dict[str, str]) -> None:
        """Store the kept values of the node encrypted (an empty map clears them)."""
        self.provision_state_encrypted = (
            crypto.encrypt(json.dumps(values, sort_keys=True)) if values else ""
        )

    @property
    def credentials_password(self) -> str:
        """The password of the login override (a lab login, shown to users like the hint)."""
        return crypto.decrypt(self.credentials_password_encrypted)

    @credentials_password.setter
    def credentials_password(self, value: str) -> None:
        """Store the password of the login override encrypted."""
        self.credentials_password_encrypted = crypto.encrypt(value)
