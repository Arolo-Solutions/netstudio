"""Tests of the role groups and ``set_role()``."""

from django.contrib.auth.models import Group
from django.test import TestCase

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services import get_role, set_role


class RoleGroupsTests(TestCase):
    """The data migration creates the three role groups."""

    def test_groups_exist(self) -> None:
        """``administrator``, ``lab_user`` and ``viewer`` exist after the migrations."""
        names = set(Group.objects.values_list("name", flat=True))
        self.assertTrue({"administrator", "lab_user", "viewer"} <= names)


class SetRoleTests(TestCase):
    """A user has exactly one role group."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One user without a role and one unrelated group."""
        cls.user = User.objects.create_user("alice", password="x")
        cls.other_group = Group.objects.create(name="not-a-role")

    def role_groups(self) -> list[str]:
        """Return the role groups of the user, sorted."""
        return sorted(self.user.groups.filter(name__in=Role.values).values_list("name", flat=True))

    def test_no_role(self) -> None:
        """A new local user has no role."""
        self.assertIsNone(get_role(self.user))

    def test_assign(self) -> None:
        """``set_role`` adds the role group."""
        set_role(self.user, Role.VIEWER)
        self.assertEqual(self.role_groups(), ["viewer"])
        self.assertEqual(get_role(self.user), Role.VIEWER)

    def test_change_replaces(self) -> None:
        """Changing the role removes the previous role group."""
        set_role(self.user, Role.VIEWER)
        set_role(self.user, Role.ADMINISTRATOR)
        self.assertEqual(self.role_groups(), ["administrator"])

    def test_repairs_several_roles(self) -> None:
        """A user put in several role groups by hand ends up with one."""
        self.user.groups.add(*Group.objects.filter(name__in=Role.values))
        set_role(self.user, "lab_user")
        self.assertEqual(self.role_groups(), ["lab_user"])

    def test_other_groups_kept(self) -> None:
        """Groups that are not role groups are not touched."""
        self.user.groups.add(self.other_group)
        set_role(self.user, Role.LAB_USER)
        self.assertTrue(self.user.groups.filter(pk=self.other_group.pk).exists())

    def test_idempotent(self) -> None:
        """Setting the same role twice keeps one group."""
        set_role(self.user, Role.LAB_USER)
        set_role(self.user, Role.LAB_USER)
        self.assertEqual(self.role_groups(), ["lab_user"])

    def test_unknown_role(self) -> None:
        """An unknown role raises ``ValueError`` and changes nothing."""
        set_role(self.user, Role.VIEWER)
        with self.assertRaises(ValueError):
            set_role(self.user, "superuser")
        self.assertEqual(self.role_groups(), ["viewer"])
