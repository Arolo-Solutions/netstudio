"""A share of a lab with a user or a team: read-only, read-write or admin."""

from django.conf import settings
from django.db import models
from django.db.models import Q


class LabShare(models.Model):
    """Gives a user, or every member of a team, read, write or admin access to a lab."""

    class Access(models.TextChoices):
        """Access given by the share, from the lowest to the highest.

        ``admin`` is write plus deleting the lab and managing its shares.
        """

        READ = "read", "Read-only"
        WRITE = "write", "Read-write"
        ADMIN = "admin", "Admin"

    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="shares")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="lab_shares",
        help_text="Set for a share with one user; empty for a team share.",
    )
    team = models.ForeignKey(
        "accounts.Team",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="lab_shares",
        help_text="Set for a share with a team; empty for a user share.",
    )
    access = models.CharField(max_length=5, choices=Access.choices, default=Access.READ)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_shares"
        verbose_name = "lab share"
        verbose_name_plural = "lab shares"
        ordering = ["lab", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(user__isnull=False, team__isnull=True)
                | Q(user__isnull=True, team__isnull=False),
                name="labs_labshare_user_xor_team",
            ),
            models.UniqueConstraint(
                fields=["lab", "user"],
                condition=Q(user__isnull=False),
                name="labs_labshare_user_unique",
            ),
            models.UniqueConstraint(
                fields=["lab", "team"],
                condition=Q(team__isnull=False),
                name="labs_labshare_team_unique",
            ),
        ]

    def __str__(self) -> str:
        """Return ``lab: user or team (access)``."""
        return f"{self.lab}: {self.user or self.team} ({self.access})"
