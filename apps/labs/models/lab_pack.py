"""A pack a lab applies (one pack per demo).

The demo is chosen once for the lab: an ordered list of packs, each pinned to one version.
Each stack instance of the lab receives, from each pack, the section of its stack (none: the
pack does not reach it). The Packs tab of the lab and the REST / MCP ``lab packs`` change it.
"""

from django.db import models


class LabPack(models.Model):
    """A pack of a lab, at a position (lower runs first) and pinned to a version."""

    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="pack_links")
    pack = models.ForeignKey(
        "catalog.Pack",
        on_delete=models.PROTECT,
        related_name="lab_links",
        help_text="A pack a lab applies cannot be deleted: take it off the lab first.",
    )
    position = models.PositiveSmallIntegerField(default=0)
    ref = models.CharField(
        max_length=255,
        blank=True,
        help_text="The branch, tag or commit the user chose; empty: the default branch.",
    )
    excluded = models.ManyToManyField(
        "labs.LabStack",
        blank=True,
        related_name="excluded_packs",
        help_text="Instances left out: they do not receive the pack although their stack has a"
        " section in it (two Collectors, one per site).",
    )
    commit = models.CharField(
        max_length=40,
        blank=True,
        help_text="The commit the lab applies (a Git pack); empty: not pinned yet, the first"
        " provisioning pins the default branch.",
    )

    class Meta:
        db_table = "lab_packs"
        ordering = ["position", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["lab", "pack"], name="lab_pack_unique"),
        ]

    def __str__(self) -> str:
        """Return ``lab: pack``."""
        return f"{self.lab_id}: {self.pack_id}"

    @property
    def pin(self) -> dict | None:
        """``{"ref", "commit"}`` when the lab is pinned to a commit of the pack, else None."""
        return {"ref": self.ref, "commit": self.commit} if self.commit else None
