"""A lab: a topology bound to one host, its state and its management network.

``Lab.host`` is set at creation and changes only through a move (an add-on package):
``save()`` refuses a new host on an existing lab. ``Lab.state`` is written only by
``transition_to()``.
"""

import ipaddress
import logging

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from apps.hosts.models import Host
from apps.labs.models.lab_share import LabShare
from apps.labs.signals import lab_state_changed

logger = logging.getLogger(__name__)

#: Letters, digits and ``-`` only: containerlab puts the name in container names.
LAB_NAME_VALIDATOR = RegexValidator(
    r"^[A-Za-z0-9-]+\Z", "Use letters, digits and - only.", code="invalid_lab_name"
)


class InvalidTransition(ValueError):
    """The lab cannot go from its current state to the requested one."""


class HostChangeRefused(ValueError):
    """The host of a lab changes only through a move, never by a save."""


class LabQuerySet(models.QuerySet):
    """Queries on labs."""

    def visible_to(self, user) -> LabQuerySet:
        """Labs ``user`` can read: every lab for an administrator.

        Others see the labs they own, the labs shared with everyone and the labs shared with
        them or with one of their teams. A user without a role sees none.
        """
        from apps.labs.services.access import is_administrator, role_of

        if not user.is_authenticated:
            return self.none()
        if is_administrator(user):
            return self.all()
        if role_of(user) is None:
            return self.none()
        return self.filter(
            Q(owner=user)
            | ~Q(everyone_access="")
            | Q(shares__user=user)
            | Q(shares__team__memberships__user=user)
        ).distinct()


class Lab(models.Model):
    """A lab of one host: name, owner, state, management network and canvas layout."""

    class State(models.TextChoices):
        """Lab states."""

        DRAFT = "draft", "Draft"
        DEPLOYING = "deploying", "Deploying"
        RUNNING = "running", "Running"
        DEGRADED = "degraded", "Degraded"
        PAUSING = "pausing", "Pausing"
        PAUSED = "paused", "Paused"
        RESUMING = "resuming", "Resuming"
        STOPPING = "stopping", "Stopping"
        STOPPED = "stopped", "Stopped"
        FAILED = "failed", "Failed"

    #: Allowed transitions, from state to the states it can go to, force stop apart.
    TRANSITIONS: dict[str, frozenset[str]] = {
        State.DRAFT: frozenset({State.DEPLOYING}),
        State.STOPPED: frozenset({State.DEPLOYING, State.DEGRADED}),
        State.FAILED: frozenset({State.DEPLOYING, State.STOPPING}),
        State.DEPLOYING: frozenset({State.RUNNING, State.DEGRADED, State.FAILED, State.STOPPING}),
        State.RUNNING: frozenset({State.STOPPING, State.PAUSING, State.DEGRADED}),
        State.DEGRADED: frozenset({State.RUNNING, State.STOPPING, State.PAUSING}),
        State.PAUSING: frozenset({State.PAUSED, State.FAILED}),
        State.PAUSED: frozenset({State.RESUMING, State.STOPPING, State.DEGRADED}),
        State.RESUMING: frozenset({State.RUNNING, State.DEGRADED, State.FAILED}),
        State.STOPPING: frozenset({State.STOPPED, State.FAILED}),
    }
    #: States with something on the host: the force stop goes from any of them to ``stopped``.
    DEPLOYED_STATES = frozenset(set(State.values) - {State.DRAFT, State.STOPPED})
    #: States that tell what runs on the host: unknown while the host is offline.
    HOST_STATES = frozenset({State.RUNNING, State.DEGRADED, State.PAUSED})
    #: Fields a plain ``save()`` of an existing lab leaves alone (see ``save()``).
    STATE_FIELDS = frozenset({"state", "state_changed_at", "cleanup_pending"})

    name = models.CharField(
        max_length=63,
        validators=[LAB_NAME_VALIDATOR],
        help_text="Unique among the labs of the host. Letters, digits and - only.",
    )
    description = models.CharField(max_length=500, blank=True)
    tags = ArrayField(models.CharField(max_length=50), default=list, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_labs"
    )
    host = models.ForeignKey(
        "hosts.Host",
        on_delete=models.PROTECT,
        related_name="labs",
        help_text="Set at creation, changed only by a move.",
    )
    state = models.CharField(
        max_length=16,
        choices=State.choices,
        default=State.DRAFT,
        editable=False,
        help_text="Written only by transition_to().",
    )
    state_changed_at = models.DateTimeField(default=timezone.now, editable=False)
    mgmt_subnet = models.CharField(
        max_length=43,
        blank=True,
        help_text="Management subnet (CIDR), allocated from the host pool at first deployment;"
        " empty until then.",
    )
    mgmt_external = models.ForeignKey(
        "hosts.HostExternalNetwork",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="labs",
        help_text="External management network of the host the lab uses instead of its own"
        " isolated bridge; empty: isolated. Its subnet is then mgmt_subnet.",
    )
    mgmt_outbound = models.BooleanField(
        default=True, help_text="Nodes on the management network reach the outside."
    )
    everyone_access = models.CharField(
        max_length=5,
        blank=True,
        default="",
        choices=LabShare.Access.choices,
        help_text="Access of every user with a role (Everyone); empty: only the owner and"
        " the selected users and teams. Viewers stay read-only.",
    )
    update_images_at_start = models.BooleanField(
        default=False, help_text="Pull newer registry images before each start."
    )
    topology_version = models.PositiveIntegerField(
        default=0, help_text="Incremented on each topology save (optimistic locking)."
    )
    layout = models.JSONField(default=dict, blank=True, help_text="Canvas positions and zoom.")
    last_started_at = models.DateTimeField(null=True, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="started_labs",
    )
    cleanup_pending = models.BooleanField(
        default=False,
        help_text="Set by a force stop: the host is cleaned when it comes back.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = LabQuerySet.as_manager()

    class Meta:
        db_table = "labs"
        verbose_name = "lab"
        verbose_name_plural = "labs"
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["host", "name"], name="labs_lab_host_name_unique"),
            models.CheckConstraint(
                condition=Q(everyone_access__in=["", *LabShare.Access.values]),
                name="labs_lab_everyone_access_valid",
            ),
            models.UniqueConstraint(
                fields=["host", "mgmt_subnet"],
                condition=~Q(mgmt_subnet="") & Q(mgmt_external__isnull=True),
                name="labs_lab_host_subnet_unique",
            ),
        ]
        indexes = [models.Index(fields=["state"], name="labs_lab_state")]

    def __str__(self) -> str:
        """Return the lab name."""
        return self.name

    def save(self, *args, **kwargs) -> None:
        """Save the lab, never its state, and refuse a change of host.

        On an existing lab, a plain ``save()`` leaves out the fields of ``STATE_FIELDS``, so a
        stale instance cannot undo a transition made meanwhile; ``state`` can never be in
        ``update_fields``: ``transition_to()`` is its only writer. ``cleanup_pending`` is
        cleared with ``save(update_fields=["cleanup_pending"])``.
        """
        if self._state.adding:
            super().save(*args, **kwargs)
            return
        update_fields = kwargs.get("update_fields")
        if update_fields is None:
            kwargs["update_fields"] = [
                field.name
                for field in self._meta.concrete_fields
                if not field.primary_key and field.name not in self.STATE_FIELDS
            ]
        elif {"state", "state_changed_at"} & set(update_fields):
            raise ValueError("Lab.state is written only by transition_to()")
        stored = Lab.objects.filter(pk=self.pk).values_list("host_id", flat=True).first()
        if stored is not None and stored != self.host_id:
            raise HostChangeRefused("The host of a lab changes only through Move.")
        super().save(*args, **kwargs)

    def clean(self) -> None:
        """Check the name is free on the host, with a message for the name field."""
        if self.name and self.host_id:
            taken = Lab.objects.filter(host_id=self.host_id, name=self.name).exclude(pk=self.pk)
            if taken.exists():
                raise ValidationError({"name": "Another lab of this host already has this name."})

    @property
    def is_external_mgmt(self) -> bool:
        """True when the lab uses an external management network of its host."""
        return self.mgmt_external_id is not None

    @property
    def mgmt_gateway(self) -> str:
        """Return the gateway of the management network, or ``""`` before the subnet is known.

        The gateway of the external network, else the first address of the lab subnet.
        """
        if self.mgmt_external_id is not None:
            return self.mgmt_external.gateway
        if not self.mgmt_subnet:
            return ""
        try:
            network = ipaddress.ip_network(self.mgmt_subnet, strict=False)
        except ValueError:
            return ""
        return str(network.network_address + 1)

    @property
    def host_unreachable(self) -> bool:
        """True when the lab runs or is paused on a host that is offline.

        Its last known state may no longer be true: the pages show it as unknown, and offer
        no action that needs the host.
        """
        return self.state in self.HOST_STATES and self.host.status == Host.Status.OFFLINE

    @property
    def is_deployed(self) -> bool:
        """True when something of the lab may be on the host (not draft, not stopped)."""
        return self.state in self.DEPLOYED_STATES

    @property
    def is_editable(self) -> bool:
        """True when the topology and the management settings can change."""
        return self.state in (self.State.DRAFT, self.State.STOPPED)

    @property
    def pending_forward_changes(self) -> int:
        """Number of port forward rules waiting for the next deployment."""
        from apps.labs.models.port_forward import PortForward

        return self.port_forwards.exclude(status=PortForward.Status.DEPLOYED).count()

    @classmethod
    def can_transition(cls, current: str, new_state: str, *, force: bool = False) -> bool:
        """Return True when ``current -> new_state`` is allowed.

        ``force`` is the force stop: any deployed state may go to ``stopped``, and only it.
        """
        if force:
            return new_state == cls.State.STOPPED and current in cls.DEPLOYED_STATES
        return new_state in cls.TRANSITIONS.get(current, frozenset())

    def transition_to(self, new_state: str, *, reason: str, force: bool = False) -> None:
        """Move the lab to ``new_state``: the only writer of ``state``.

        The stored state is read under a row lock, so two concurrent callers cannot both leave
        the same state. A force stop also sets ``cleanup_pending``. Raises
        ``InvalidTransition`` when the transition is not in the table.
        """
        if new_state not in self.State.values:
            raise InvalidTransition(f"Unknown lab state: {new_state!r}")
        with transaction.atomic():
            locked = Lab.objects.select_for_update().filter(pk=self.pk)
            current = locked.values_list("state", flat=True).get()
            if not self.can_transition(current, new_state, force=force):
                kind = "force stop" if force else "transition"
                raise InvalidTransition(f"Lab {self.name}: {kind} {current} -> {new_state} refused")
            now = timezone.now()
            fields = {"state": new_state, "state_changed_at": now, "updated_at": now}
            if force:
                fields["cleanup_pending"] = True
            Lab.objects.filter(pk=self.pk).update(**fields)
        for field, value in fields.items():
            setattr(self, field, value)
        logger.info("Lab %s: %s -> %s (%s)", self.pk, current, new_state, reason)
        lab_state_changed.send(sender=Lab, lab=self, state=new_state)
