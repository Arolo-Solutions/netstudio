"""Membership of a user in a team."""

from django.conf import settings
from django.db import models


class TeamMembership(models.Model):
    """A user belongs to a team at most once."""

    team = models.ForeignKey("accounts.Team", on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="team_memberships"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "team_memberships"
        verbose_name = "team membership"
        verbose_name_plural = "team memberships"
        ordering = ["team__name", "user__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "user"], name="accounts_teammembership_unique_team_user"
            ),
        ]

    def __str__(self) -> str:
        """Return ``team: user``."""
        return f"{self.team}: {self.user}"
