"""What an edition adds to the accounts: a source of people, a tab of the Teams page, members that
come from elsewhere. The functions below stand for those of the package."""

from dataclasses import replace

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.accounts.services import set_role
from apps.accounts.services.users import is_sso_account
from apps.core.edition import TeamSource, TeamTab

HERE = "apps.accounts.tests.test_edition_hooks"
HTMX = {"HX-Request": "true"}


def source() -> str:
    """``Edition.sign_in_source``."""
    return "the test directory"


def role() -> str:
    """``Edition.sign_in_role``."""
    return "Their badge gives the role."


def tabs(request) -> list[TeamTab]:
    """``Edition.team_tabs``: any template of Core does."""
    return [
        TeamTab(
            "badges", "Badges", 3, "team/partials/tab_teams.html", {"teams": [], "team_count": 0}
        )
    ]


def team_sources() -> dict[int, TeamSource]:
    """``Edition.team_sources``: every account named from-* comes from a group."""
    users = User.objects.filter(username__startswith="from-").values_list("pk", flat=True)
    return {team.pk: TeamSource(("net-ops",), frozenset(users)) for team in Team.objects.all()}


EDITION = replace(
    settings.EDITION,
    sign_in_source=f"{HERE}.source",
    sign_in_role=f"{HERE}.role",
    team_tabs=f"{HERE}.tabs",
    team_sources=f"{HERE}.team_sources",
)


@override_settings(EDITION=EDITION)
class EditionHookTests(TestCase):
    """The Teams page with these hooks."""

    def setUp(self) -> None:
        """An administrator, and a team with a member of each kind."""
        self.admin = User.objects.create_user("root", password="local-pass-1")
        set_role(self.admin, Role.ADMINISTRATOR)
        self.client.force_login(self.admin)
        self.person = User.objects.create_user("from-badge")
        self.team = Team.objects.create(name="Operations")
        for user in (self.admin, self.person):
            self.team.memberships.create(user=user)

    def test_texts_and_tab(self) -> None:
        """The Users tab names the source; the added tab has its count."""
        url = reverse("accounts:teams")
        page = self.client.get(url + "?tab=users")
        self.assertContains(page, "Users come from the test directory")
        self.assertContains(page, "Their badge gives the role.")
        self.assertContains(page, "Badges")
        self.assertEqual(self.client.get(url + "?tab=badges", headers=HTMX).status_code, 200)
        self.assertTrue(is_sso_account(self.person))
        self.assertFalse(is_sso_account(self.admin))

    def test_members_from_elsewhere_stay(self) -> None:
        """Shown apart, not offered, and kept whatever is posted."""
        url = reverse("accounts:team_edit", args=[self.team.pk])
        response = self.client.get(url, headers=HTMX)
        self.assertContains(response, "From net-ops")
        self.assertNotContains(response, f'<option value="{self.person.pk}"')
        self.client.post(url, {"name": "Operations", "members": []}, headers=HTMX)
        self.assertEqual(list(self.team.members.all()), [self.person])
