"""containerlab labs found on a host but not deployed by NetStudio."""

from django.db import models


class UnmanagedLab(models.Model):
    """A lab the daemon inventory lists on a host with no NetStudio lab behind it.

    Rebuilt on each inventory: a lab no longer listed is deleted, a lab still listed keeps its
    row (``seen_at`` is when NetStudio first found it, ``managed_as`` stays). Shown on the host
    page, with Manage; its subnet is skipped when NetStudio allocates a management
    subnet on the host. A lab whose nodes all appear in the topology file of another one is
    ``grouped_in`` it: one row, one Manage.
    """

    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="unmanaged_labs")
    name = models.CharField(max_length=128, help_text="containerlab lab name.")
    nodes = models.JSONField(
        default=list,
        blank=True,
        help_text="Containers: [{name, container, state, kind, image_id}].",
    )
    network = models.CharField(max_length=128, blank=True, help_text="Management network.")
    subnet = models.CharField(
        max_length=64, blank=True, help_text="IPv4 subnet of the management network."
    )
    topology_file = models.CharField(
        max_length=1024,
        blank=True,
        help_text="Topology file of the lab on the host (clab-topo-file label).",
    )
    topology_nodes = models.JSONField(
        default=list,
        blank=True,
        help_text="Node names the topology file declares"
        " (empty when the daemon could not read it).",
    )
    grouped_in = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="grouped",
        help_text="Unmanaged lab whose topology file holds every node of this one.",
    )
    managed_as = models.ForeignKey(
        "labs.Lab",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hand_run_labs",
        help_text="NetStudio lab created from it by Manage.",
    )
    seen_at = models.DateTimeField(help_text="When NetStudio first found it on the host.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "unmanaged_labs"
        verbose_name = "unmanaged lab"
        verbose_name_plural = "unmanaged labs"
        ordering = ["host_id", "name"]
        constraints = [
            models.UniqueConstraint(fields=["host", "name"], name="hosts_unmanagedlab_host_name"),
        ]

    def __str__(self) -> str:
        """Return the lab name and the host."""
        return f"Unmanaged lab {self.name} on host {self.host_id}"

    @property
    def running(self) -> int:
        """Number of running containers."""
        return sum(1 for node in self.nodes if node.get("state") == "running")

    @property
    def node_names(self) -> list[str]:
        """Names of the nodes that have a container, sorted."""
        return sorted(node.get("name", "") for node in self.nodes)
