"""Effective access on a lab and ``LabAccessMixin``: the permissions matrix."""

from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.labs.models import Lab, LabShare
from apps.labs.services.access import (
    Access,
    effective_access,
    has_access,
    satisfies,
    writable_lab_ids,
)
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_team, make_user

R, W, A = Access.READ, Access.WRITE, Access.ADMIN

#: How the user relates to the lab: owner, shares (user and team, with their access) or none.
RELATIONS = {
    "owner": {"owner": True},
    "user_read": {"user": R},
    "user_write": {"user": W},
    "team_read": {"team": R},
    "team_write": {"team": W},
    "user_read_team_write": {"user": R, "team": W},
    "user_write_team_read": {"user": W, "team": R},
    "user_admin": {"user": A},
    "team_admin": {"team": A},
    "user_read_team_admin": {"user": R, "team": A},
    "user_admin_team_write": {"user": A, "team": W},
    # Everyone access of the lab.
    "everyone_read": {"everyone": R},
    "everyone_write": {"everyone": W},
    "everyone_admin": {"everyone": A},
    "everyone_read_user_write": {"everyone": R, "user": W},
    "everyone_write_team_read": {"everyone": W, "team": R},
    "none": {},
}

#: Expected effective access per role (``superuser`` has no role group) and relation.
MATRIX = {
    "administrator": dict.fromkeys(RELATIONS, A),
    "superuser": dict.fromkeys(RELATIONS, A),
    "lab_user": {
        "owner": A,
        "user_read": R,
        "user_write": W,
        "team_read": R,
        "team_write": W,
        "user_read_team_write": W,
        "user_write_team_read": W,
        "user_admin": A,
        "team_admin": A,
        "user_read_team_admin": A,
        "user_admin_team_write": A,
        "everyone_read": R,
        "everyone_write": W,
        "everyone_admin": A,
        "everyone_read_user_write": W,
        "everyone_write_team_read": W,
        "none": None,
    },
    "viewer": {**dict.fromkeys(RELATIONS, R), "none": None},
    "no_role": dict.fromkeys(RELATIONS, None),
}

ROLES = {
    "administrator": Role.ADMINISTRATOR,
    "lab_user": Role.LAB_USER,
    "viewer": Role.VIEWER,
    "no_role": None,
}


def build_matrix(host) -> dict[tuple[str, str], tuple[User, Lab]]:
    """Create one user and one lab per (role, relation) cell; return them by cell."""
    other = make_user("other-owner")
    cells = {}
    for role_name in MATRIX:
        for relation, setup in RELATIONS.items():
            username = f"{role_name}-{relation}".replace("_", "-")
            if role_name == "superuser":
                user = User.objects.create_superuser(username, password="pw")
            else:
                user = make_user(username, ROLES[role_name])
            owner = user if setup.get("owner") else other
            lab = make_lab(owner, host, name=username, everyone_access=setup.get("everyone", ""))
            if "user" in setup:
                LabShare.objects.create(lab=lab, user=user, access=setup["user"])
            if "team" in setup:
                team = make_team(f"team-{username}", user)
                LabShare.objects.create(lab=lab, team=team, access=setup["team"])
            cells[role_name, relation] = (user, lab)
    return cells


class EffectiveAccessTests(TestCase):
    """``effective_access`` and ``Lab.objects.visible_to`` over the whole matrix."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The matrix, on one host."""
        cls.cells = build_matrix(make_host())

    def test_matrix(self) -> None:
        """Every role and relation gets the access of the permissions matrix."""
        for (role_name, relation), (user, lab) in self.cells.items():
            with self.subTest(role=role_name, relation=relation):
                self.assertEqual(effective_access(user, lab), MATRIX[role_name][relation])

    def test_visible_to_matches(self) -> None:
        """A lab is listed for a user exactly when the user has some access on it."""
        for (role_name, relation), (user, lab) in self.cells.items():
            with self.subTest(role=role_name, relation=relation):
                visible = Lab.objects.visible_to(user).filter(pk=lab.pk).exists()
                self.assertEqual(visible, MATRIX[role_name][relation] is not None)

    def test_visible_to_counts(self) -> None:
        """No duplicate rows with two shares; an administrator sees every lab."""
        user, lab = self.cells["lab_user", "user_read_team_write"]
        # Plus the labs shared with everyone of the matrix, once each.
        everyone = list(Lab.objects.exclude(everyone_access="").order_by("name"))
        self.assertEqual(
            list(Lab.objects.visible_to(user).order_by("name")),
            sorted([lab, *everyone], key=lambda row: row.name),
        )
        admin, _ = self.cells["administrator", "none"]
        self.assertEqual(Lab.objects.visible_to(admin).count(), Lab.objects.count())

    def test_everyone_reaches_every_user(self) -> None:
        """An Everyone access reaches a user with no share, as a viewer read-only; a user
        without a role still gets nothing. The lab list counts it as writable at write."""
        _, lab = self.cells["lab_user", "everyone_write"]
        newcomer = make_user("newcomer")
        self.assertEqual(effective_access(newcomer, lab), W)
        self.assertIn(lab, Lab.objects.visible_to(newcomer))
        self.assertIn(lab.pk, writable_lab_ids(newcomer, Lab.objects.all()))
        self.assertEqual(effective_access(make_user("newviewer", Role.VIEWER), lab), R)
        self.assertIsNone(effective_access(make_user("nobody", None), lab))
        _, read_lab = self.cells["lab_user", "everyone_read"]
        self.assertNotIn(read_lab.pk, writable_lab_ids(newcomer, Lab.objects.all()))

    def test_other_team_member_shares(self) -> None:
        """A team share reaches every member of the team, not only the one in the cell."""
        _, lab = self.cells["lab_user", "team_write"]
        team = lab.shares.get().team
        colleague = make_user("colleague")
        team.memberships.create(user=colleague)
        self.assertEqual(effective_access(colleague, lab), W)

    def test_has_access(self) -> None:
        """Admin satisfies write and read; write read; not the other way; None nothing."""
        self.assertTrue(satisfies(W, R))
        self.assertTrue(satisfies(A, W))
        self.assertTrue(satisfies(A, R))
        self.assertFalse(satisfies(R, W))
        self.assertFalse(satisfies(W, A))
        self.assertFalse(satisfies(None, R))
        user, lab = self.cells["viewer", "user_write"]
        self.assertTrue(has_access(user, lab, "read"))
        self.assertFalse(has_access(user, lab, "write"))
        user, lab = self.cells["viewer", "team_admin"]
        self.assertFalse(has_access(user, lab, "admin"))


@override_settings(ROOT_URLCONF="apps.labs.tests.urls")
class LabAccessMixinTests(TestCase):
    """The mixin over the matrix: 200, 403 (access too low) or 404 (no access)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The matrix, on one host."""
        cls.cells = build_matrix(make_host())

    def request(self, user: User | None, lab_id: int, action: str, htmx=False, refused=False):
        """GET the read or write probe of ``lab_id`` as ``user`` (anonymous when None).

        A refusal (403, 404) is logged by ``django.request`` as a warning, checked when
        ``refused``.
        """
        self.client.logout()
        if user:
            self.client.force_login(user)
        url = f"/test/labs/{lab_id}/{action}/"
        headers = HTMX if htmx else {}
        if refused:
            with self.assertLogs("django.request", level="WARNING"):
                return self.client.get(url, **headers)
        return self.client.get(url, **headers)

    def expected_status(self, access: Access | None, action: str) -> int:
        """Status the matrix gives for ``action`` with ``access``."""
        if access is None:
            return 404
        return 200 if satisfies(access, action) else 403

    def test_matrix_full_page_and_htmx(self) -> None:
        """Every cell, read, write and admin view, through htmx and not."""
        for (role_name, relation), (user, lab) in self.cells.items():
            access = MATRIX[role_name][relation]
            for action in ("read", "write", "admin"):
                for htmx in (False, True):
                    with self.subTest(role=role_name, relation=relation, action=action, htmx=htmx):
                        status = self.expected_status(access, action)
                        response = self.request(user, lab.pk, action, htmx, status != 200)
                        self.assertEqual(response.status_code, status)
                        if status == 200:
                            self.assertEqual(response.content.decode(), f"{lab.name}:{access}")

    def test_htmx_403_is_a_fragment(self) -> None:
        """A read-only user on a write view gets the bare 403 fragment through htmx."""
        user, lab = self.cells["lab_user", "user_read"]
        response = self.request(user, lab.pk, "write", htmx=True, refused=True)
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, '<aside class="ar-rail">', status_code=403)

    def test_admin_view_403_names_the_cause(self) -> None:
        """Write access on an admin view: the 403 says admin access is needed, not read-only."""
        user, lab = self.cells["lab_user", "team_write"]
        response = self.request(user, lab.pk, "admin", refused=True)
        self.assertContains(response, "Admin access needed", status_code=403)
        self.assertContains(response, "Ask its owner for admin access.", status_code=403)
        user, lab = self.cells["lab_user", "user_read"]
        response = self.request(user, lab.pk, "admin", refused=True)
        self.assertContains(response, "Read-only access", status_code=403)

    def test_unknown_lab_is_404(self) -> None:
        """A lab that does not exist is a 404, even for an administrator."""
        admin, _ = self.cells["administrator", "none"]
        self.assertEqual(self.request(admin, 999999, "read", refused=True).status_code, 404)

    def test_anonymous(self) -> None:
        """Anonymous: the login page, with ``HX-Redirect`` through htmx; the lab is not read."""
        _, lab = self.cells["lab_user", "owner"]
        response = self.request(None, lab.pk, "read")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response["Location"])
        response = self.request(None, lab.pk, "read", htmx=True)
        self.assertIn("/login", response["HX-Redirect"])
