"""Teams: user groups managed by administrators, separate from the role groups."""

from django.conf import settings
from django.db import models


class Team(models.Model):
    """A group of users that labs can be shared with."""

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True)
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="accounts.TeamMembership",
        related_name="teams",
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "teams"
        verbose_name = "team"
        verbose_name_plural = "teams"
        ordering = ["name"]

    def __str__(self) -> str:
        """Return the team name."""
        return self.name
