"""Tests of the Teams and users page.

Both paths of each HTMX view: fragment and ``HX-Trigger`` through htmx, full page or
redirect otherwise. The refusal of the other roles is in ``apps.core.tests.test_security``.
"""

import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Team
from apps.accounts.roles import Role
from apps.accounts.services import get_role
from apps.labs.models import LabShare
from apps.labs.services.access import Access, effective_access
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_team, make_user

TEAMS_URL = reverse("accounts:teams")


def triggers(response) -> dict:
    """Return the events of the ``HX-Trigger`` header."""
    return json.loads(response.get("HX-Trigger", "{}"))


class TeamsPageTestCase(TestCase):
    """An administrator, two lab users in a team, and a lab shared with the team."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Build the data of the page."""
        cls.admin = make_user("alice", Role.ADMINISTRATOR)
        cls.bob = make_user("bob", Role.LAB_USER)
        cls.amine = make_user("amine", Role.LAB_USER)
        cls.team = make_team("Network team", cls.bob)
        cls.lab = make_lab(cls.admin, make_host(), name="bgp-peering")
        LabShare.objects.create(lab=cls.lab, team=cls.team, access=Access.WRITE)

    def setUp(self) -> None:
        """Sign the administrator in."""
        self.client.force_login(self.admin)


class TeamListTests(TeamsPageTestCase):
    """The page, its two tabs and the rail entry."""

    def test_full_page(self) -> None:
        """Teams with their members and shared labs, the Users tab count, the active rail entry."""
        response = self.client.get(TEAMS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Teams and users</h1>", html=True)
        self.assertContains(response, "Network team")
        self.assertContains(response, "bgp-peering")
        self.assertNotContains(response, 'id="team-members"')
        self.assertContains(response, 'aria-current="page"><svg class="ic" aria-hidden="true">')
        self.assertContains(response, '<span class="cnt" id="user-count">3</span>', html=True)
        self.assertIn("HX-Request", response["Vary"])

    def test_users_tab_htmx(self) -> None:
        """Through htmx the Users tab is a fragment; the own role cannot be changed."""
        response = self.client.get(TEAMS_URL + "?tab=users", **HTMX)
        html = response.content.decode()
        self.assertNotIn("<html", html)
        self.assertIn(f'id="user-{self.amine.pk}"', html)
        self.assertIn('title="You cannot change your own role"', html)

    def test_users_tab_callout_follows_sso(self) -> None:
        """The callout tells the same story as the sign-in page: SSO accounts only when
        OIDC is configured, local accounts otherwise."""
        from django.test import override_settings

        from apps.accounts.tests.test_oidc import OIDC_SETTINGS

        html = self.client.get(TEAMS_URL + "?tab=users", **HTMX).content.decode()
        self.assertNotIn("Users come from the SSO", html)
        self.assertIn("Users are local accounts", html)
        with override_settings(**OIDC_SETTINGS):
            html = self.client.get(TEAMS_URL + "?tab=users", **HTMX).content.decode()
        self.assertIn("Users come from the SSO", html)
        with override_settings(**OIDC_SETTINGS, OIDC_PROVIDER_NAME="Example SSO"):
            html = self.client.get(TEAMS_URL + "?tab=users", **HTMX).content.decode()
        self.assertIn("Users come from Example SSO", html)

    def test_users_tab_order_and_cells(self) -> None:
        """Grouped by role, a dash for no team, the last sign-in by day."""
        viewer = make_user("bea", Role.VIEWER)
        no_role = make_user("zed", None)
        other_admin = make_user("zoe", Role.ADMINISTRATOR)
        self.amine.last_login = timezone.now()
        self.amine.save(update_fields=["last_login"])
        response = self.client.get(TEAMS_URL + "?tab=users", **HTMX)
        html = response.content.decode()
        rows = [
            html.index(f'id="user-{user.pk}"')
            for user in (self.admin, other_admin, self.amine, self.bob, viewer, no_role)
        ]
        self.assertEqual(rows, sorted(rows))
        self.assertNotIn(">None<", html)
        self.assertIn('<span class="p2-muted">–</span>', html)
        self.assertIn(">today, ", html)
        self.assertIn(">never<", html)

    def test_team_name_opens_the_dialog(self) -> None:
        """No members panel: the team name opens the team dialog, the count names members."""
        response = self.client.get(f"{TEAMS_URL}?tab=teams", **HTMX)
        edit_url = reverse("accounts:team_edit", args=[self.team.pk])
        self.assertContains(response, f'class="p2-model" href="{edit_url}" hx-get="{edit_url}"')
        self.assertContains(response, 'title="bob">1</td>')


class TeamFormTests(TeamsPageTestCase):
    """New team and edit."""

    def test_create_htmx(self) -> None:
        """The dialog posts, the Teams tab comes back out of band with a toast."""
        data = {"name": " Ops  team ", "description": "On call", "members": [self.amine.pk]}
        response = self.client.post(reverse("accounts:team_new"), data, **HTMX)
        self.assertEqual(response.status_code, 200)
        team = Team.objects.get(name="Ops team")
        self.assertEqual(triggers(response)["notify"]["status"], "success")
        self.assertIn('id="teams-pane" hx-swap-oob="true"', response.content.decode())
        self.assertEqual(list(team.members.all()), [self.amine])

    def test_create_invalid(self) -> None:
        """An empty name, or the name of another team in another case, is a 422 on the field."""
        for name in ("", "NETWORK team"):
            with self.subTest(name=name):
                response = self.client.post(reverse("accounts:team_new"), {"name": name}, **HTMX)
                self.assertEqual(response.status_code, 422)
                self.assertContains(response, "is-invalid", status_code=422)
        self.assertEqual(Team.objects.count(), 1)

    def test_create_full_page(self) -> None:
        """Without htmx the form is a page and the POST redirects to the Teams tab."""
        page = self.client.get(reverse("accounts:team_new"))
        self.assertContains(page, "<h1>New team</h1>")
        # One searchable multiple select, an option per active user (3).
        self.assertContains(page, 'name="members"', count=1)
        self.assertContains(page, "as-multiple")
        self.assertEqual(len(page.context["form"].fields["members"].queryset), 3)
        response = self.client.post(reverse("accounts:team_new"), {"name": "Ops"})
        self.assertRedirects(response, f"{TEAMS_URL}?tab=teams")
        self.assertFalse(Team.objects.get(name="Ops").members.exists())

    def test_edit(self) -> None:
        """The dialog ticks the members; the POST saves name, description and members."""
        url = reverse("accounts:team_edit", args=[self.team.pk])
        dialog = self.client.get(url, **HTMX)
        self.assertContains(dialog, f'<option value="{self.bob.pk}" selected>')
        self.assertContains(dialog, " selected>", count=1)
        data = {"name": "Network", "description": "Builders", "members": [self.amine.pk]}
        response = self.client.post(url, data, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.team.refresh_from_db()
        self.assertEqual((self.team.name, self.team.description), ("Network", "Builders"))
        self.assertEqual(list(self.team.members.all()), [self.amine])
        # Membership drives the access the team's shares give.
        self.assertEqual(effective_access(self.amine, self.lab), Access.WRITE)
        self.assertIsNone(effective_access(self.bob, self.lab))

    def test_edit_unknown_member(self) -> None:
        """A user who is not in the list is a 422 on the field; nothing changes."""
        url = reverse("accounts:team_edit", args=[self.team.pk])
        response = self.client.post(url, {"name": "Network team", "members": [999999]}, **HTMX)
        self.assertContains(response, "Pick users from the list.", status_code=422)
        self.assertEqual(list(self.team.members.all()), [self.bob])

    def test_inactive_member_is_kept(self) -> None:
        """An inactive member stays a choice, so saving the dialog does not drop them."""
        self.bob.is_active = False
        self.bob.save(update_fields=["is_active"])
        dialog = self.client.get(reverse("accounts:team_edit", args=[self.team.pk]), **HTMX)
        self.assertContains(dialog, f'value="{self.bob.pk}"')


class TeamDeleteTests(TeamsPageTestCase):
    """Delete a team."""

    def test_confirmation(self) -> None:
        """The dialog says what goes with the team."""
        response = self.client.get(reverse("accounts:team_delete", args=[self.team.pk]), **HTMX)
        self.assertContains(response, "Its 1 member keeps their account and role.")
        self.assertContains(response, "The 1 lab share of the team is removed")

    def test_delete(self) -> None:
        """Memberships and lab shares go; the members keep their account and own access."""
        self.assertEqual(effective_access(self.bob, self.lab), Access.WRITE)
        response = self.client.post(reverse("accounts:team_delete", args=[self.team.pk]))
        self.assertRedirects(response, f"{TEAMS_URL}?tab=teams")
        self.assertFalse(Team.objects.exists())
        self.assertFalse(LabShare.objects.exists())
        self.assertIsNone(effective_access(self.bob, self.lab))
        self.assertEqual(get_role(self.bob), Role.LAB_USER)


class UserRoleTests(TeamsPageTestCase):
    """Change the role of a user."""

    def url(self, user) -> str:
        """URL of the role change of ``user``."""
        return reverse("accounts:user_role", args=[user.pk])

    def test_change_htmx(self) -> None:
        """The row comes back with the new role and a toast."""
        response = self.client.post(self.url(self.amine), {"role": Role.VIEWER}, **HTMX)
        self.assertEqual(get_role(self.amine), Role.VIEWER)
        self.assertEqual(triggers(response)["notify"]["message"], "amine is now Viewer")
        self.assertContains(response, f'<tr class="p2-row" id="user-{self.amine.pk}">')
        self.assertContains(response, '<option value="viewer" selected>')

    def test_change_full_page(self) -> None:
        """Without htmx the POST redirects to the Users tab."""
        response = self.client.post(self.url(self.amine), {"role": Role.VIEWER})
        self.assertRedirects(response, f"{TEAMS_URL}?tab=users")
        self.assertEqual(get_role(self.amine), Role.VIEWER)

    def test_own_role_refused(self) -> None:
        """An administrator cannot demote themselves (NetStudio keeps an administrator)."""
        response = self.client.post(self.url(self.admin), {"role": Role.VIEWER}, **HTMX)
        self.assertEqual(get_role(self.admin), Role.ADMINISTRATOR)
        self.assertEqual(triggers(response)["notify"]["status"], "error")

    def test_lab_owner_to_viewer_confirms(self) -> None:
        """Making a lab owner a viewer opens a dialog with the impact; nothing changes yet."""
        make_lab(self.bob, self.lab.host, name="ospf-a")
        make_lab(self.bob, self.lab.host, name="ospf-b")
        response = self.client.post(self.url(self.bob), {"role": Role.VIEWER}, **HTMX)
        self.assertEqual(get_role(self.bob), Role.LAB_USER)
        self.assertEqual(response["HX-Retarget"], "#modal-container")
        self.assertContains(response, 'id="role-confirm-modal"')
        self.assertContains(response, "bob owns 2 labs and will only read them as a Viewer")
        self.assertContains(response, '<input type="hidden" name="confirm" value="1">', html=True)
        # The row comes back out of band with the role in force, for Cancel.
        self.assertContains(response, f'id="user-{self.bob.pk}" hx-swap-oob="true"')
        self.assertContains(response, '<option value="lab_user" selected>')
        self.assertNotIn("notify", triggers(response))

    def test_lab_owner_to_viewer_confirmed(self) -> None:
        """With ``confirm=1`` the role is set, the dialog closes and the toast uses the label."""
        make_lab(self.bob, self.lab.host, name="ospf-a")
        data = {"role": Role.VIEWER, "confirm": "1"}
        response = self.client.post(self.url(self.bob), data, **HTMX)
        self.assertEqual(get_role(self.bob), Role.VIEWER)
        self.assertEqual(triggers(response)["notify"]["message"], "bob is now Viewer")
        after_settle = json.loads(response["HX-Trigger-After-Settle"])
        self.assertEqual(after_settle["close-modal"], {"modal_id": "role-confirm-modal"})

    def test_lab_owner_to_viewer_full_page(self) -> None:
        """Without htmx the confirmation is a page, then the POST redirects."""
        make_lab(self.bob, self.lab.host, name="ospf-a")
        response = self.client.post(self.url(self.bob), {"role": Role.VIEWER})
        self.assertContains(response, "Make bob a Viewer?")
        self.assertEqual(get_role(self.bob), Role.LAB_USER)
        response = self.client.post(self.url(self.bob), {"role": Role.VIEWER, "confirm": "1"})
        self.assertRedirects(response, f"{TEAMS_URL}?tab=users")
        self.assertEqual(get_role(self.bob), Role.VIEWER)

    def test_promotion_to_administrator_confirms(self) -> None:
        """Making someone an administrator (they can do everything) asks first, then applies."""
        response = self.client.post(self.url(self.amine), {"role": Role.ADMINISTRATOR}, **HTMX)
        self.assertEqual(get_role(self.amine), Role.LAB_USER)
        self.assertContains(response, 'id="role-confirm-modal"')
        self.assertContains(response, "Make amine an Administrator?")
        self.assertContains(response, "amine will be able to do everything")
        self.assertNotIn("notify", triggers(response))
        data = {"role": Role.ADMINISTRATOR, "confirm": "1"}
        response = self.client.post(self.url(self.amine), data, **HTMX)
        self.assertEqual(get_role(self.amine), Role.ADMINISTRATOR)
        self.assertEqual(triggers(response)["notify"]["message"], "amine is now Administrator")

    def test_other_changes_apply_at_once(self) -> None:
        """A user without labs made viewer, an administrator made lab user: no dialog."""
        self.client.post(self.url(self.amine), {"role": Role.VIEWER}, **HTMX)
        self.assertEqual(get_role(self.amine), Role.VIEWER)
        other_admin = make_user("zoe", Role.ADMINISTRATOR)
        self.client.post(self.url(other_admin), {"role": Role.LAB_USER}, **HTMX)
        self.assertEqual(get_role(other_admin), Role.LAB_USER)

    def test_unknown_role(self) -> None:
        """A value outside the three roles changes nothing."""
        response = self.client.post(self.url(self.amine), {"role": "root"}, **HTMX)
        self.assertEqual(get_role(self.amine), Role.LAB_USER)
        self.assertEqual(triggers(response)["notify"]["message"], "Pick one of the three roles.")


class UsersTableTests(TestCase):
    """The Users tab as a filterable table: search, role and team filters, sort, pages."""

    TABLE = {**HTMX, "HTTP_HX_TARGET": "users-table"}

    @classmethod
    def setUpTestData(cls) -> None:
        from apps.accounts.models import Team, TeamMembership

        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.viewer = make_user("victor", Role.VIEWER)
        cls.bob = make_user("bob")
        cls.team = Team.objects.create(name="Network team")
        TeamMembership.objects.create(team=cls.team, user=cls.bob)

    def names(self, query: dict) -> list[str]:
        self.client.force_login(self.admin)
        response = self.client.get(TEAMS_URL, {"tab": "users", **query}, **self.TABLE)
        self.assertTemplateUsed(response, "team/partials/users_table.html")
        return [user.username for user in response.context["users"]]

    def test_default_order_is_by_role(self) -> None:
        self.assertEqual(self.names({}), ["admin", "bob", "victor"])

    def test_sort_by_name(self) -> None:
        self.assertEqual(self.names({"sort": "-user"}), ["victor", "bob", "admin"])

    def test_filters_and_search(self) -> None:
        self.assertEqual(self.names({"role": "viewer"}), ["victor"])
        self.assertEqual(self.names({"team": self.team.pk}), ["bob"])
        self.assertEqual(self.names({"q": "VIC"}), ["victor"])
        self.assertEqual(
            self.names({"role": "bogus", "team": "x", "sort": "?"}), ["admin", "bob", "victor"]
        )

    def test_headers_and_no_match(self) -> None:
        self.client.force_login(self.admin)
        page = self.client.get(TEAMS_URL, {"tab": "users", "role": "viewer"})
        self.assertContains(page, 'aria-label="Filter role (filtered)"')
        none = self.client.get(TEAMS_URL, {"tab": "users", "q": "nobody"}, **self.TABLE)
        self.assertContains(none, "No user matches these filters")
        self.assertContains(none, 'href="/teams/?tab=users">Clear filters</a>')

    def test_pages(self) -> None:
        for number in range(25):
            make_user(f"user-{number:02d}")
        self.client.force_login(self.admin)
        response = self.client.get(TEAMS_URL, {"tab": "users", "sort": "user"}, **self.TABLE)
        self.assertContains(response, "Showing 1 to 25 of 28")
        self.assertContains(response, "?tab=users&amp;sort=user&amp;page=2")
