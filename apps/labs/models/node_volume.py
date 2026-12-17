"""A Docker volume of an app node.

The row outlives its node: removing the volume or its node in ``save_topology`` sets
``remove_pending`` and ``node = NULL`` until the daemon confirms the removal on the host.
``docker_name`` is made from ids at creation, so renaming the node or the lab keeps the data.
"""

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q

from apps.catalog.models.template_volume import is_valid_mount_path
from apps.labs.models.lab import Lab


class NodeVolume(models.Model):
    """A named folder of an app kept from one run to the next."""

    class Status(models.TextChoices):
        """Lifecycle of the volume on the host."""

        ACTIVE = "active", "Active"
        CLEAR_PENDING = "clear_pending", "Clear pending"
        REMOVE_PENDING = "remove_pending", "Remove pending"

    node = models.ForeignKey(
        "labs.Node",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="volumes",
        help_text="Empty once the volume or its node is removed, until the host confirms.",
    )
    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="volumes")
    name = models.SlugField(max_length=63, help_text="Unique on the node.")
    path = models.CharField(
        max_length=255, help_text="Absolute mount path in the container, unique on the node."
    )
    docker_name = models.CharField(
        max_length=100,
        blank=True,
        editable=False,
        help_text="netstudio-<lab id>-<volume id>, set at creation, never changed.",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    created_on_host_at = models.DateTimeField(null=True, blank=True)
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    size_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_node_volumes"
        verbose_name = "volume"
        verbose_name_plural = "volumes"
        ordering = ["lab", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["node", "name"],
                condition=Q(node__isnull=False),
                name="labs_nodevolume_name_unique",
            ),
            models.UniqueConstraint(
                fields=["node", "path"],
                condition=Q(node__isnull=False),
                name="labs_nodevolume_path_unique",
            ),
            models.UniqueConstraint(
                fields=["docker_name"],
                condition=~Q(docker_name=""),
                name="labs_nodevolume_docker_name_unique",
            ),
            models.CheckConstraint(condition=~Q(path="/"), name="labs_nodevolume_path_not_root"),
        ]

    def __str__(self) -> str:
        """Return ``docker name (name:path)``."""
        return f"{self.docker_name} ({self.name}:{self.path})"

    def save(self, *args, **kwargs) -> None:
        """Copy the node's lab and, at creation, set ``docker_name`` from the ids."""
        if self.node_id and not self.lab_id:
            self.lab_id = self.node.lab_id
        if self.pk is not None or self.docker_name:
            # A volume that adopts an existing Docker volume (Manage) comes with its name.
            super().save(*args, **kwargs)
            return
        with transaction.atomic():
            super().save(*args, **kwargs)
            self.docker_name = self.free_docker_name()
            NodeVolume.objects.filter(pk=self.pk).update(docker_name=self.docker_name)

    def free_docker_name(self) -> str:
        """Return ``netstudio-<lab id>-<volume id>``, with ``-2``, ``-3``... when taken.

        A volume adopted from a lab started by hand keeps its Docker name, which may be of the
        same shape as the generated ones (``netstudio-17-18``): the name must be free in the
        database, and not be a volume NetStudio found on the host of the lab either.
        """
        base = f"netstudio-{self.lab_id}-{self.pk}"
        candidate, number = base, 1
        while self.docker_name_taken(candidate):
            number += 1
            candidate = f"{base}-{number}"
        return candidate

    def docker_name_taken(self, name: str) -> bool:
        """True when ``name`` is the Docker name of another row or an orphan of the lab host."""
        # hosts imports labs: imported here, not at the top.
        from apps.hosts.models import OrphanVolume

        if NodeVolume.objects.filter(docker_name=name).exclude(pk=self.pk).exists():
            return True
        host_id = Lab.objects.filter(pk=self.lab_id).values_list("host_id", flat=True).first()
        return OrphanVolume.objects.filter(host_id=host_id, name=name).exists()

    def clean(self) -> None:
        """Only on app nodes, with an absolute path other than ``/``."""
        errors = {}
        if self.node_id and not self.node.is_app:
            errors["node"] = "Only apps have volumes."
        if self.path and not is_valid_mount_path(self.path):
            errors["path"] = "Enter an absolute path other than /, for example /var/lib/grafana."
        if errors:
            raise ValidationError(errors)
