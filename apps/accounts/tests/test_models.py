"""Tests of the accounts models."""

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase

from apps.accounts.models import Team, TeamMembership, User


class UserModelTests(TestCase):
    """The custom user model."""

    def test_is_auth_user_model(self) -> None:
        """``AUTH_USER_MODEL`` is the accounts user, stored in ``users``."""
        self.assertIs(get_user_model(), User)
        self.assertEqual(User._meta.db_table, "users")

    def test_oidc_sub_unique_but_optional(self) -> None:
        """Several local users have no subject; a subject belongs to one user."""
        User.objects.create_user("a")
        User.objects.create_user("b")
        User.objects.create_user("c", oidc_sub="sub-1")
        with self.assertRaises(IntegrityError):
            User.objects.create_user("d", oidc_sub="sub-1")


class TeamTests(TestCase):
    """Teams and memberships."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One team and one user."""
        cls.team = Team.objects.create(name="network", description="Network team")
        cls.user = User.objects.create_user("alice")

    def test_members(self) -> None:
        """A membership makes the user a member, reachable from both sides."""
        TeamMembership.objects.create(team=self.team, user=self.user)
        self.assertEqual(list(self.team.members.all()), [self.user])
        self.assertEqual(list(self.user.teams.all()), [self.team])

    def test_membership_unique(self) -> None:
        """A user is in a team at most once."""
        TeamMembership.objects.create(team=self.team, user=self.user)
        with self.assertRaises(IntegrityError):
            TeamMembership.objects.create(team=self.team, user=self.user)

    def test_name_unique(self) -> None:
        """Team names are unique."""
        with self.assertRaises(IntegrityError):
            Team.objects.create(name="network")
