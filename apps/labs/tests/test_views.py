"""Lab pages: list, new and import dialogs, lab page tabs, settings and shares."""

import json
import re

from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.accounts.roles import Role
from apps.hosts.facts import GB
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, NodeVolume, PortForward
from apps.labs.services.access import effective_access
from apps.labs.services.crud import LabCrud
from apps.labs.services.labs import RenameRefused, auto_host, lab_counts, update_lab
from apps.labs.tests.helpers import (
    HTMX,
    make_app_template,
    make_host,
    make_lab,
    make_node,
    make_team,
    make_user,
)
from apps.labs.tests.topology_data import make_templates
from apps.labs.views.shares import NOT_OWNER

IMPORT_FILE = """
name: imported
topology:
  nodes:
    spine1:
      kind: nokia_srlinux
      image: ghcr.io/nokia/srlinux:25.7.1
    app:
      kind: linux
      binds:
        - data:/data
  links:
    - endpoints: ["spine1:e1-1", "app:eth1"]
"""

TAB = {**HTMX, "HTTP_HX_TARGET": "tab-content"}
ROWS = {**HTMX, "HTTP_HX_TARGET": "labs-table"}


def deploy(lab: Lab, state: str = Lab.State.RUNNING) -> None:
    """Move a draft ``lab`` to ``state`` through the state machine."""
    lab.transition_to(Lab.State.DEPLOYING, reason="test")
    if state != Lab.State.DEPLOYING:
        lab.transition_to(state, reason="test")


def messages_of(response) -> list[str]:
    """Return the flash messages of ``response``."""
    return [str(message) for message in get_messages(response.wsgi_request)]


class Fixture(TestCase):
    """Users of every role, two hosts, labs owned and shared."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Owner, admin, viewer, a lab user with a read share, one with a write share."""
        cls.owner = make_user("owner")
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.reader = make_user("reader")
        cls.writer = make_user("writer")
        cls.stranger = make_user("stranger")
        cls.host = make_host(status=Host.Status.ONLINE)
        cls.host2 = make_host("lab-host-2", status=Host.Status.ONLINE)
        cls.lab = make_lab(cls.owner, cls.host, "dc-fabric", tags=["evpn", "demo"])
        cls.other = make_lab(cls.reader, cls.host2, "ospf-areas", tags=["ospf"])
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        LabShare.objects.create(lab=cls.lab, user=cls.writer, access=LabShare.Access.WRITE)
        LabShare.objects.create(lab=cls.lab, user=cls.viewer, access=LabShare.Access.READ)

    def url(self, suffix: str = "") -> str:
        """Return the URL of the lab page, or of one of its sub-resources."""
        return f"/labs/{self.lab.pk}/{suffix}"


class PermissionTests(Fixture):
    """Who sees what: 404 without access, 403 when the access is too low."""

    def test_anonymous_goes_to_login(self) -> None:
        """Every page sends an anonymous user to the login page; HTMX gets HX-Redirect."""
        for url in ("/", "/labs/new", "/labs/import", self.url(), self.url("settings")):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/login/"))
                response = self.client.get(url, **HTMX)
                self.assertTrue(response["HX-Redirect"].startswith("/login/"))

    def test_lab_page_hidden_without_access(self) -> None:
        """A user without access gets 404 on the lab page and its actions."""
        self.client.force_login(self.stranger)
        for method, url in (
            ("get", self.url()),
            ("post", self.url("settings")),
            ("post", self.url("network")),
            ("post", self.url("shares/add")),
        ):
            with self.subTest(url=url), self.assertLogs("django.request", level="WARNING"):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 404)

    def test_read_only_cannot_save(self) -> None:
        """Read-only users and viewers get 403 on every write, full page and HTMX."""
        share = self.lab.shares.get(user=self.reader)
        urls = [
            self.url("settings"),
            self.url("network"),
            self.url("shares/add"),
            self.url(f"shares/{share.pk}/access"),
            self.url(f"shares/{share.pk}/remove"),
        ]
        for user in (self.reader, self.viewer):
            self.client.force_login(user)
            for url in urls:
                for headers in ({}, HTMX):
                    with self.subTest(user=user.username, url=url):
                        with self.assertLogs("django.request", level="WARNING"):
                            response = self.client.post(url, {"access": "write"}, **headers)
                        self.assertEqual(response.status_code, 403)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.shares.count(), 3)

    def test_viewer_cannot_create(self) -> None:
        """Viewers and users without a role cannot open the new lab or import dialogs."""
        no_role = make_user("waiting", None)
        for user in (self.viewer, no_role):
            self.client.force_login(user)
            for url in ("/labs/new", "/labs/import"):
                with self.subTest(user=user.username, url=url):
                    with self.assertLogs("django.request", level="WARNING"):
                        self.assertEqual(self.client.get(url, **HTMX).status_code, 403)
                    with self.assertLogs("django.request", level="WARNING"):
                        self.assertEqual(self.client.post(url, {}).status_code, 403)

    def test_only_admin_access_changes_shares(self) -> None:
        """A user with a read-write share edits the lab but cannot change its shares."""
        self.client.force_login(self.writer)
        response = self.client.post(
            self.url("shares/add"), {"target": f"user:{self.stranger.pk}", "access": "read"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(messages_of(response), [NOT_OWNER])
        share = self.lab.shares.get(user=self.reader)
        response = self.client.post(self.url(f"shares/{share.pk}/remove"), **HTMX)
        self.assertEqual(response.status_code, 403)
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["message"], NOT_OWNER)
        self.assertTrue(LabShare.objects.filter(pk=share.pk).exists())
        response = self.client.get(self.url() + "?tab=settings")
        self.assertContains(response, "Only the owner and users with admin access change the")
        self.assertNotContains(response, "Add a user or a team")

    def test_admin_share_manages_shares(self) -> None:
        """An admin share, direct or through a team, adds, changes and removes shares, admin
        included."""
        direct = make_user("direct-admin")
        member = make_user("team-admin")
        team = make_team("ops", member)
        LabShare.objects.create(lab=self.lab, user=direct, access=LabShare.Access.ADMIN)
        LabShare.objects.create(lab=self.lab, team=team, access=LabShare.Access.ADMIN)
        reader = self.lab.shares.get(user=self.reader)
        for user in (direct, member):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(self.url() + "?tab=settings")
                self.assertContains(page, "Add a user or a team")
                self.assertContains(page, '<option value="admin">Admin</option>')
                LabShare.objects.filter(lab=self.lab, user=self.stranger).delete()
                response = self.client.post(
                    self.url("shares/add"),
                    {"target": f"user:{self.stranger.pk}", "access": "admin"},
                    **HTMX,
                )
                self.assertEqual(response.status_code, 200)
                added = self.lab.shares.get(user=self.stranger)
                self.assertEqual(added.access, LabShare.Access.ADMIN)
                response = self.client.post(
                    self.url(f"shares/{reader.pk}/access"), {"access": "admin"}, **HTMX
                )
                self.assertEqual(response.status_code, 200)
                reader.refresh_from_db()
                self.assertEqual(reader.access, LabShare.Access.ADMIN)
                LabShare.objects.filter(pk=reader.pk).update(access=LabShare.Access.READ)
                response = self.client.post(self.url(f"shares/{added.pk}/remove"), **HTMX)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(LabShare.objects.filter(pk=added.pk).exists())

    def test_viewer_with_admin_share_only_reads(self) -> None:
        """A viewer with an admin share gets read access: no share controls, 403 on change."""
        LabShare.objects.filter(lab=self.lab, user=self.viewer).update(access=LabShare.Access.ADMIN)
        self.client.force_login(self.viewer)
        page = self.client.get(self.url() + "?tab=settings")
        self.assertNotContains(page, "Add a user or a team")
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(
                self.url("shares/add"), {"target": f"user:{self.stranger.pk}", "access": "read"}
            )
        self.assertEqual(response.status_code, 403)


class ListTests(Fixture):
    """The lab list: visible labs, tabs, filters, KPIs."""

    def get_rows(self, user, query: str = "") -> str:
        """Return the rows fragment of the lab list for ``user``."""
        self.client.force_login(user)
        response = self.client.get(f"/{query}", **ROWS)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<html")
        return response.content.decode()

    def test_long_name_truncated(self) -> None:
        """The name cell and the page title carry the full name for the ellipsis (labs.css)."""
        name = "a" * 63
        Lab.objects.filter(pk=self.lab.pk).update(name=name)
        rows = self.get_rows(self.owner)
        link = f'href="/labs/{self.lab.pk}/" title="{name}">'
        self.assertIn(f'<td class="lab-name-cell"><a class="p2-model ns-mono" {link}', rows)
        page = self.client.get(f"/labs/{self.lab.pk}/").content.decode()
        self.assertIn(f'<span class="ns-mono lab-title" title="{name}">{name}</span>', page)

    def test_rows_reload_during_an_operation(self) -> None:
        """A lab deploying or stopping makes the rows reload until it ends."""
        self.assertNotIn("data-rows-poll", self.get_rows(self.owner))
        for state in (Lab.State.DEPLOYING, Lab.State.STOPPING):
            with self.subTest(state=state):
                Lab.objects.filter(pk=self.lab.pk).update(state=state)
                rows = self.get_rows(self.owner)
                self.assertIn(
                    'hx-trigger="load delay:3s" hx-target="#labs-table" hx-swap="outerHTML"', rows
                )
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.assertNotIn("data-rows-poll", self.get_rows(self.owner))

    def test_full_page(self) -> None:
        """The page shows the KPIs, the tabs with their counts and the visible labs."""
        deploy(self.lab)
        self.client.force_login(self.reader)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Vary"], "HX-Request, Cookie")
        html = response.content.decode()
        self.assertIn("dc-fabric", html)
        self.assertIn("ospf-areas", html)
        self.assertIn('All <span class="cnt" id="scope-count-all">2</span>', html)
        self.assertIn('Mine <span class="cnt" id="scope-count-mine">1</span>', html)
        self.assertIn('Shared with me <span class="cnt" id="scope-count-shared">1</span>', html)
        self.assertIn('<div class="k">Running</div><div class="n">1</div>', html)
        self.assertIn('<div class="k">Hosts online</div><div class="n">2 / 2</div>', html)
        self.assertIn("New lab", html)
        self.assertIn('<div class="sub">0 in maintenance, 0 pending</div>', html)
        # An offline host is counted too, so the card accounts for every host.
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        html = self.client.get("/").content.decode()
        self.assertIn('<div class="sub">1 offline, 0 in maintenance, 0 pending</div>', html)

    def test_only_visible_labs(self) -> None:
        """A user sees the labs they own or that are shared with them; admins see all."""
        self.assertNotIn("ospf-areas", self.get_rows(self.writer))
        self.assertIn("dc-fabric", self.get_rows(self.writer))
        stranger = self.get_rows(self.stranger)
        self.assertNotIn("dc-fabric", stranger)
        self.assertIn("No labs yet", stranger)
        admin = self.get_rows(self.admin)
        self.assertIn("dc-fabric", admin)
        self.assertIn("ospf-areas", admin)

    def test_scopes(self) -> None:
        """Mine keeps the labs the user owns, Shared with me the others."""
        mine = self.get_rows(self.reader, "?scope=mine")
        self.assertIn("ospf-areas", mine)
        self.assertNotIn("dc-fabric", mine)
        shared = self.get_rows(self.reader, "?scope=shared")
        self.assertIn("dc-fabric", shared)
        self.assertNotIn("ospf-areas", shared)

    def test_filters(self) -> None:
        """Search on name, host, state, owner, team and tag filters."""
        team = make_team("Network team", self.stranger)
        LabShare.objects.create(lab=self.other, team=team)
        deploy(self.lab)
        cases = {
            "?q=FABRIC": "dc-fabric",
            f"?host={self.host2.pk}": "ospf-areas",
            "?state=running": "dc-fabric",
            f"?owner={self.reader.pk}": "ospf-areas",
            f"?team={team.pk}": "ospf-areas",
            "?tag=evpn": "dc-fabric",
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                html = self.get_rows(self.admin, query)
                self.assertIn(expected, html)
                other = "ospf-areas" if expected == "dc-fabric" else "dc-fabric"
                self.assertNotIn(other, html)
        self.assertIn("No lab matches", self.get_rows(self.admin, "?q=nothing"))

    def test_unknown_filter_values_ignored(self) -> None:
        """A bad state or id does not fail the page."""
        html = self.get_rows(self.admin, "?state=bogus&host=x&scope=nope")
        self.assertIn("dc-fabric", html)
        self.assertIn("ospf-areas", html)

    def test_node_count_and_owner(self) -> None:
        """Rows show the node count and the owner."""
        router = make_app_template()
        make_node(self.lab, router, "app1")
        make_node(self.lab, router, "app2")
        html = self.get_rows(self.owner)
        self.assertIn('<td class="p2-num">2</td>', html)
        self.assertIn(">owner<", html)

    def test_viewer_has_no_create_buttons(self) -> None:
        """Viewers do not see New lab and Import."""
        self.client.force_login(self.viewer)
        response = self.client.get("/")
        self.assertNotContains(response, "New lab")
        self.assertNotContains(response, "Import .clab.yml")

    def test_empty_states_per_role_and_scope(self) -> None:
        """A viewer is not told to create labs; Mine and Shared have their own empty text."""
        viewer = self.get_rows(self.viewer, "?scope=mine")
        self.assertIn("does not create them", viewer)
        self.assertNotIn("Labs you create", viewer)
        self.assertIn("Labs you create or import", self.get_rows(self.stranger, "?scope=mine"))
        shared = self.get_rows(self.stranger, "?scope=shared")
        self.assertIn("Labs shared with you or your teams show up here.", shared)
        self.assertNotIn("Labs you create", self.get_rows(make_user("emma", Role.VIEWER)))

    def test_team_filter_lists_the_teams_of_visible_labs(self) -> None:
        """Like hosts and owners, the team filter offers the teams of the labs the user sees."""
        shared = make_team("Network team")
        other = make_team("Prelude dev")
        LabShare.objects.create(lab=self.lab, team=shared)
        LabShare.objects.create(lab=self.other, team=other)
        self.client.force_login(self.viewer)
        html = self.client.get("/").content.decode()
        self.assertIn(f'<option value="{shared.pk}">Network team</option>', html)
        self.assertNotIn("Prelude dev", html)

    def test_host_links_for_admins_only(self) -> None:
        """Host pages are for administrators: other users see the host name as text."""
        link = f'href="/hosts/{self.host.pk}/"'
        self.assertIn(link, self.get_rows(self.admin))
        self.assertNotIn(link, self.get_rows(self.owner))

    def test_quick_actions(self) -> None:
        """Rows carry the action of the state, Map and Studio; the action needs write access."""
        team = make_team("Writers", self.stranger)
        LabShare.objects.create(lab=self.lab, team=team, access=LabShare.Access.WRITE)
        make_node(self.lab, make_app_template(), "app1")
        actions = {
            Lab.State.DRAFT: 'data-action="start"',
            Lab.State.RUNNING: 'data-action="stop"',
            Lab.State.DEGRADED: 'data-action="stop"',
            Lab.State.PAUSED: 'data-action="resume"',
            Lab.State.STOPPED: 'data-action="start"',
            Lab.State.FAILED: 'data-action="retry"',
        }
        for state, action in actions.items():
            with self.subTest(state=state):
                Lab.objects.filter(pk=self.lab.pk).update(state=state)
                for user in (self.owner, self.writer, self.stranger, self.admin):
                    html = self.get_rows(user, "?q=dc-fabric")
                    self.assertIn(action, html)
                    self.assertIn('data-tip="Map"', html)
                    self.assertIn('data-tip="Studio"', html)
                for user in (self.reader, self.viewer):
                    html = self.get_rows(user, "?q=dc-fabric")
                    self.assertNotIn("data-action=", html)
                    self.assertIn('data-tip="Map"', html)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        self.assertNotIn("data-action=", self.get_rows(self.owner, "?q=dc-fabric"))

    def test_no_start_without_nodes(self) -> None:
        """A lab with no node: Start disabled in its row and on its page."""
        self.client.force_login(self.owner)
        html = self.get_rows(self.owner, "?q=dc-fabric")
        self.assertNotIn('data-action="start"', html)
        self.assertIn("add nodes in the studio first", html)
        page = self.client.get(self.url()).content.decode()
        self.assertNotIn('data-action="start"', page)
        self.assertIn('disabled title="Add nodes in the studio first"', page)

    def test_offline_host_labs_are_unknown(self) -> None:
        """A host that goes down: its running and paused labs show as unknown, with no
        action that needs the host; draft and failed labs keep their state."""
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        for state in (Lab.State.RUNNING, Lab.State.DEGRADED, Lab.State.PAUSED):
            with self.subTest(state=state):
                Lab.objects.filter(pk=self.lab.pk).update(state=state)
                html = self.get_rows(self.owner, "?q=dc-fabric")
                self.assertIn(">Unknown</span>", html)
                self.assertIn("Host lab-host-1 is offline", html)
                self.assertNotIn("data-action=", html)
                page = self.client.get(self.url()).content.decode()
                self.assertIn('data-action="force-stop"', page)
                self.assertNotIn('data-action="stop"', page)
                self.assertNotIn('data-action="resume"', page)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.assertEqual(lab_counts(self.owner).running, 0)
        self.assertNotIn("dc-fabric", self.get_rows(self.owner, "?state=running"))
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.FAILED)
        self.assertIn(">Failed</span>", self.get_rows(self.owner, "?q=dc-fabric"))
        self.client.force_login(self.admin)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        tab = self.client.get(f"/hosts/{self.host.pk}/", {"tab": "labs"})
        self.assertContains(tab, ">Unknown</span>")


class EmptyInstallTests(TestCase):
    """The empty home page says the first steps: a host, then a lab."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a lab user and a viewer, no host and no lab."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.lab_user = make_user("lab-user")
        cls.viewer = make_user("viewer", Role.VIEWER)

    def page(self, user) -> str:
        """Return the full home page of ``user``."""
        self.client.force_login(user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_administrator_without_host(self) -> None:
        """Two steps, each with its link: add a host (the Add host dialog of the Hosts page,
        with its stylesheet), then create a lab."""
        page = self.page(self.admin)
        self.assertIn("No host yet", page)
        self.assertIn(
            '<a href="/hosts/new" hx-get="/hosts/new" hx-target="#modal-container">Add a host</a>',
            page,
        )
        self.assertIn("css/hosts.css", page)
        dialog = self.client.get("/hosts/new", headers={"HX-Request": "true"})
        self.assertContains(dialog, 'id="host-modal"')
        self.assertIn('hx-get="/labs/new" hx-target="#modal-container">Create a lab</a>', page)
        self.assertNotIn("No labs yet", page)

    def test_administrator_with_a_host(self) -> None:
        """One sentence and the New lab button."""
        make_host("lab-host-1")
        page = self.page(self.admin)
        self.assertIn("No labs yet", page)
        self.assertIn("Create a lab, or import a containerlab topology.", page)
        self.assertEqual(page.count('hx-get="/labs/new"'), 2)
        self.assertNotIn("No host yet", page)
        self.assertNotIn("css/hosts.css", page)

    def test_others_without_host_ask_an_administrator(self) -> None:
        """A lab user or a viewer is told to ask an administrator; no link to the hosts."""
        for user in (self.lab_user, self.viewer):
            with self.subTest(user=user.username):
                page = self.page(user)
                self.assertIn("No host yet", page)
                self.assertIn("Ask an administrator to add one.", page)
                self.assertNotIn('href="/hosts/new"', page)

    def test_filtered_list_keeps_the_no_match_state(self) -> None:
        """With a filter on, the list says nothing matches, not the first steps."""
        self.client.force_login(self.admin)
        rows = self.client.get("/?q=nothing", **ROWS).content.decode()
        self.assertIn("No lab matches these filters", rows)
        self.assertNotIn("No host yet", rows)


class ListTableTests(Fixture):
    """The lab list as a filterable table: column filters, sort, pages, the URL."""

    def names(self, html: str) -> list[str]:
        """Return the lab names of the rows, in their order."""
        return re.findall(r'class="p2-model ns-mono" href="/labs/\d+/" title="([^"]+)"', html)

    def get(self, query: str = "", **headers):
        self.client.force_login(self.admin)
        return self.client.get(f"/{query}", **ROWS, **headers)

    def test_column_filters_in_the_headers(self) -> None:
        """State, host, owner and tag are column filters; the team stays in the toolbar."""
        self.client.force_login(self.admin)
        html = self.client.get("/?tag=ospf").content.decode()
        for name in ("state", "host", "owner", "tag"):
            self.assertIn(f'name="{name}" value=', html)
        self.assertIn(
            'name="tag" value="ospf" class="dashboard-filter" form="labs-table-filters"', html
        )
        self.assertIn('aria-label="Filter tags (filtered)"', html)
        self.assertIn('id="labs-table-filters"', html)
        self.assertEqual(self.names(html), ["ospf-areas"])

    def test_sort(self) -> None:
        """By state, then name, by default; a header sorts by its column, a second click turns
        the order."""
        self.assertEqual(self.names(self.get().content.decode()), ["dc-fabric", "ospf-areas"])
        html = self.get("?sort=-name").content.decode()
        self.assertEqual(self.names(html), ["ospf-areas", "dc-fabric"])
        self.assertIn('aria-sort="descending"', html)
        html = self.get("?sort=host").content.decode()
        self.assertIn('aria-sort="ascending"', html)
        self.assertIn('href="/?sort=-host"', html)

    def test_state_order_and_states_in_use(self) -> None:
        """By state by default: degraded, running, paused, resuming, ... drafts last; the state
        filter offers only the states of the labs."""
        states = {
            "a-draft": Lab.State.DRAFT,
            "b-resuming": Lab.State.RESUMING,
            "c-paused": Lab.State.PAUSED,
            "d-running": Lab.State.RUNNING,
            "e-degraded": Lab.State.DEGRADED,
        }
        Lab.objects.all().delete()
        for name, state in states.items():
            make_lab(self.owner, self.host, name, state=state)
        html = self.get().content.decode()
        self.assertEqual(
            self.names(html), ["e-degraded", "d-running", "c-paused", "b-resuming", "a-draft"]
        )
        self.assertIn('data-value="degraded"', html)
        self.assertNotIn('data-value="stopped"', html)
        self.assertNotIn('data-value="failed"', html)

    def test_pages(self) -> None:
        """Past 25 labs a pager comes, which keeps the filters and the sort."""
        for number in range(30):
            make_lab(self.owner, self.host, f"lab-{number:02d}")
        html = self.get(f"?host={self.host.pk}&sort=-name").content.decode()
        self.assertIn("Showing 1 to 25 of 31", html)
        self.assertIn(f"?host={self.host.pk}&amp;sort=-name&amp;page=2", html)
        second = self.get(f"?host={self.host.pk}&sort=-name&page=2").content.decode()
        self.assertEqual(
            self.names(second), ["lab-04", "lab-03", "lab-02", "lab-01", "lab-00", "dc-fabric"]
        )

    def test_bad_values_ignored(self) -> None:
        """A bad sort, page or filter lists every lab by name."""
        html = self.get("?sort=nope&page=zz&state=bogus&tag=nope").content.decode()
        self.assertEqual(self.names(html), ["dc-fabric", "ospf-areas"])

    def test_polls_keep_the_query(self) -> None:
        """The reload during an operation and after a quick action ask the same query."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        html = self.get("?scope=all&sort=-name&q=fab").content.decode()
        self.assertIn(
            'hx-get="/?scope=all&amp;sort=-name&amp;q=fab" hx-trigger="load delay:3s"', html
        )
        self.assertIn(
            'hx-get="/?scope=all&amp;sort=-name&amp;q=fab" hx-trigger="lab-action from:body"', html
        )
        # The poll asks the URL the user sees: no new history entry.
        polled = self.get(
            "?scope=all&sort=-name&q=fab",
            HTTP_HX_CURRENT_URL="http://x/?scope=all&sort=-name&q=fab",
        )
        self.assertNotIn("HX-Push-Url", polled)
        changed = self.get("?scope=all&q=fab&sort=-name&state=running")
        self.assertEqual(changed["HX-Push-Url"], "/?scope=all&q=fab&sort=-name&state=running")

    def test_clear_keeps_the_scope(self) -> None:
        """Clear filters keeps the tab the user is on."""
        html = self.get("?scope=mine&q=nothing").content.decode()
        self.assertIn('href="/?scope=mine">Clear filters</a>', html)
        self.assertIn("<thead>", html)


class CreateTests(Fixture):
    """New lab dialog (Create)."""

    def setUp(self) -> None:
        """Sign in as a lab user."""
        self.client.force_login(self.writer)

    def post(self, **overrides):
        """POST the dialog through HTMX."""
        data = {"name": "bgp-lab", "host": self.host.pk, "description": "BGP", "tags": "bgp, x"}
        data.update(overrides)
        return self.client.post("/labs/new", data, **HTMX)

    def test_modal(self) -> None:
        """HTMX gets the modal with the hosts; a plain GET goes back to the list."""
        maintenance = make_host("lab-host-3", status=Host.Status.MAINTENANCE, maintenance=True)
        response = self.client.get("/labs/new", **HTMX)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="m-new"', html)
        self.assertIn("lab-host-1 · 0 labs", html)
        # One deployed lab on a host without limit: "1 lab", not "1 labs".
        deploy(self.lab)
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn(">lab-host-1 · 1 lab<", html)
        self.assertIn(f'<option value="{maintenance.pk}" disabled>lab-host-3 · maintenance', html)
        self.assertRedirects(self.client.get("/labs/new"), "/", fetch_redirect_response=False)

    def test_offline_host_marked(self) -> None:
        """An offline host can take a draft lab, and its option says it is offline."""
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn(f'<option value="{self.host.pk}">lab-host-1 · offline · 0 labs', html)

    def test_no_host(self) -> None:
        """No host that takes a lab: the dialogs say so, and point admins to Hosts."""
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertNotIn('id="no-open-host"', html)
        Host.objects.update(status=Host.Status.MAINTENANCE)
        for url in ("/labs/new", "/labs/import"):
            with self.subTest(url=url):
                html = self.client.get(url, **HTMX).content.decode()
                self.assertIn("No host takes a new lab now", html)
                self.assertIn("Ask an administrator to bring a host back.", html)
                # The import can still replace a lab, which needs no new host.
                check = self.assertIn if url == "/labs/new" else self.assertNotIn
                check('type="submit" disabled', html)
        Lab.objects.all().delete()
        Host.objects.all().delete()
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn("No host yet", html)
        self.assertIn("Ask an administrator to add one.", html)
        self.client.force_login(self.admin)
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn('<a class="p2-link" href="/hosts/">Go to Hosts</a> to add one', html)

    def test_create(self) -> None:
        """A valid dialog creates a draft lab owned by the user and opens the studio."""
        response = self.post()
        lab = Lab.objects.get(name="bgp-lab")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], f"/labs/{lab.pk}/studio")
        self.assertEqual(
            (lab.owner, lab.host, lab.state, lab.tags),
            (self.writer, self.host, Lab.State.DRAFT, ["bgp", "x"]),
        )

    def test_access_choice_in_the_dialog(self) -> None:
        """The dialog offers Everyone (the default, read-only), the users (not the creator) and
        teams, or Private."""
        team = make_team("Network team", self.reader)
        html = self.client.get("/labs/new", **HTMX).content.decode()
        everyone = html.index('<option value="everyone" selected>Everyone</option>')
        selected = html.index('<option value="selected">Selected users and teams</option>')
        private = html.index('<option value="private">Private: you and the administrators')
        self.assertLess(everyone, selected)
        self.assertLess(selected, private)
        level = re.search(r'<select name="everyone_access".*?</select>', html, re.S).group()
        self.assertIn('<option value="read" selected>', level)
        self.assertIn(f'value="team:{team.pk}"', html)
        self.assertIn(f'value="user:{self.reader.pk}"', html)
        self.assertNotIn(f'value="user:{self.writer.pk}"', html)
        # No choice posted: a private lab, as before.
        self.post()
        lab = Lab.objects.get(name="bgp-lab")
        self.assertEqual((lab.everyone_access, lab.shares.count()), ("", 0))

    def test_create_for_selected_users_and_teams(self) -> None:
        """Ticked users and teams get one share each, at the chosen level."""
        team = make_team("Network team", self.stranger)
        targets = [f"user:{self.reader.pk}", f"team:{team.pk}"]
        response = self.post(mode="selected", shared_with=targets, share_access="write")
        self.assertEqual(response.status_code, 204)
        lab = Lab.objects.get(name="bgp-lab")
        self.assertEqual(lab.everyone_access, "")
        self.assertEqual(
            {(s.user_id, s.team_id, s.access) for s in lab.shares.all()},
            {(self.reader.pk, None, "write"), (None, team.pk, "write")},
        )
        self.assertEqual(effective_access(self.stranger, lab), LabShare.Access.WRITE)

    def test_create_for_everyone(self) -> None:
        """Everyone: the level is on the lab, ticked users are ignored."""
        response = self.post(
            mode="everyone", everyone_access="read", shared_with=[f"user:{self.reader.pk}"]
        )
        self.assertEqual(response.status_code, 204)
        lab = Lab.objects.get(name="bgp-lab")
        self.assertEqual((lab.everyone_access, lab.shares.count()), ("read", 0))
        self.assertEqual(effective_access(self.stranger, lab), LabShare.Access.READ)

    def test_create_refuses_unknown_targets(self) -> None:
        """A target outside the list (the creator, an unknown id) is a 422 on the field."""
        for target in (f"user:{self.writer.pk}", "user:999999", "team:x"):
            with self.subTest(target=target):
                response = self.post(mode="selected", shared_with=[target])
                self.assertContains(
                    response, "Pick users and teams from the list.", status_code=422
                )
        self.assertFalse(Lab.objects.filter(name="bgp-lab").exists())

    def test_tags_normalised(self) -> None:
        """One spelling per tag: lowercase, no space inside, no blank, no repeat."""
        self.post(tags="ospf, Test, ospf, a b,, C , c,  ,ü, Area  0")
        lab = Lab.objects.get(name="bgp-lab")
        self.assertEqual(lab.tags, ["ospf", "test", "a-b", "c", "ü", "area-0"])

    def test_create_full_page(self) -> None:
        """Without HTMX, the POST redirects to the studio with a message."""
        response = self.client.post("/labs/new", {"name": "bgp-lab", "host": self.host.pk})
        lab = Lab.objects.get(name="bgp-lab")
        self.assertRedirects(response, f"/labs/{lab.pk}/studio", fetch_redirect_response=False)
        self.assertEqual(messages_of(response), ["Lab bgp-lab created"])

    def test_invalid(self) -> None:
        """Errors come back in the modal with 422, on the field they concern."""
        cases = {
            "name": ({"name": "bad name"}, "Use letters, digits and - only."),
            "taken": ({"name": "dc-fabric"}, "Another lab of this host already has this name."),
            "host": ({"host": ""}, "Pick a host."),
        }
        for case, (overrides, message) in cases.items():
            with self.subTest(case=case):
                response = self.post(**overrides)
                self.assertEqual(response.status_code, 422)
                self.assertContains(response, message, status_code=422)
                self.assertContains(response, "is-invalid", status_code=422)
        self.assertFalse(Lab.objects.filter(name="bgp-lab").exists())

    def test_same_name_on_another_host(self) -> None:
        """A name is unique per host only."""
        self.assertEqual(self.post(name="dc-fabric", host=self.host2.pk).status_code, 204)

    def test_closed_host_refused(self) -> None:
        """A host in maintenance or pending cannot get a new lab."""
        pending = make_host("lab-host-4")
        self.assertEqual(pending.status, Host.Status.PENDING)
        response = self.post(host=pending.pk)
        self.assertContains(response, "Pick a host.", status_code=422)

    def test_invalid_full_page(self) -> None:
        """Without HTMX, an invalid POST goes back to the list with an error message."""
        response = self.client.post("/labs/new", {"name": ""})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(messages_of(response), ["The lab was not created: check the fields."])

    def test_create_private(self) -> None:
        """Private: no share and no Everyone, even with users ticked before the switch."""
        response = self.post(mode="private", shared_with=[f"user:{self.reader.pk}"])
        self.assertEqual(response.status_code, 204)
        lab = Lab.objects.get(name="bgp-lab")
        self.assertEqual((lab.everyone_access, lab.shares.count()), ("", 0))
        self.assertIsNone(effective_access(self.stranger, lab))

    def test_dialog_layout(self) -> None:
        """Short texts; description, tags and network in a "More" section, closed by default
        and open again when one of its fields has an error or a value."""
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn("Starts as a draft and opens in the studio.", html)
        self.assertIn('placeholder="dc-fabric"', html)
        self.assertIn('placeholder="ospf, training"', html)
        self.assertIn("<summary>More: description, tags, management network", html)
        self.assertIn("<details>", html)
        for removed in ("Letters, digits and", "One host per lab", "None chosen", "Fixed for"):
            self.assertNotIn(removed, html)
        opened = {
            "an error": {"tags": "x" * 51},
            "a value": {"name": "bad name", "description": "BGP"},
        }
        for case, overrides in opened.items():
            with self.subTest(case=case):
                response = self.post(**overrides)
                self.assertContains(response, "<details open>", status_code=422)
        response = self.post(name="bad name", description="", tags="")
        self.assertContains(response, "<details>", status_code=422)


class AutoHostTests(Fixture):
    """Automatic host of the new lab dialog: ``auto_host`` and the ``auto`` value."""

    def setUp(self) -> None:
        """Sign in as a lab user; lab-host-1 has 100 GB free, lab-host-2 200 GB."""
        self.client.force_login(self.writer)
        self.set_free(self.host, 100)
        self.set_free(self.host2, 200)

    @staticmethod
    def set_free(host: Host, gb: int | None, **fields) -> None:
        """Report ``gb`` GB of free disk for ``host`` (None: not reported)."""
        facts = {} if gb is None else {"disk_free_bytes": gb * GB}
        Host.objects.filter(pk=host.pk).update(facts=facts, **fields)

    def test_most_free_disk(self) -> None:
        """Same free memory (here none reported): the online host with the most free disk."""
        self.assertEqual(auto_host(), self.host2)
        self.set_free(self.host2, None)
        self.assertEqual(auto_host(), self.host, "a host that reports its disk comes first")

    def test_most_free_memory_first(self) -> None:
        """Free memory decides before free disk; the option says how much is free."""
        Host.objects.filter(pk=self.host.pk).update(
            facts={"disk_free_bytes": 100 * GB, "memory_free_bytes": 32 * GB}
        )
        Host.objects.filter(pk=self.host2.pk).update(
            facts={"disk_free_bytes": 200 * GB, "memory_free_bytes": 8 * GB}
        )
        self.assertEqual(auto_host(), self.host)
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn(">Automatic: lab-host-1 (32 GB RAM free)</option>", html)

    def test_only_online_hosts(self) -> None:
        """Offline, in error, in maintenance or pending: not picked."""
        for status in ("offline", "error", "maintenance", "pending"):
            with self.subTest(status=status):
                Host.objects.filter(pk=self.host2.pk).update(status=status)
                self.assertEqual(auto_host(), self.host)
        Host.objects.update(status=Host.Status.OFFLINE)
        self.assertIsNone(auto_host())

    def test_ties(self) -> None:
        """Same free disk: the fewest deployed labs, then the name."""
        self.set_free(self.host2, 100)
        self.assertEqual(auto_host(), self.host)
        deploy(self.lab)
        self.assertEqual(auto_host(), self.host2)

    def test_option(self) -> None:
        """First option of Host, selected: Automatic and the host picked now."""
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn('<option value="auto" selected>Automatic: lab-host-2</option>', html)
        self.assertNotIn("Pick a host</option>", html)
        Host.objects.update(status=Host.Status.OFFLINE)
        html = self.client.get("/labs/new", **HTMX).content.decode()
        self.assertIn(">Automatic: no host available</option>", html)

    def test_picked_at_submit(self) -> None:
        """The pick is made again when the form is posted; a host can still be chosen."""
        self.client.get("/labs/new", **HTMX)
        self.set_free(self.host, 300)
        response = self.client.post("/labs/new", {"name": "auto-lab", "host": "auto"}, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(Lab.objects.get(name="auto-lab").host, self.host)
        self.client.post("/labs/new", {"name": "manual", "host": self.host2.pk}, **HTMX)
        self.assertEqual(Lab.objects.get(name="manual").host, self.host2)

    def test_no_host_available(self) -> None:
        """Automatic with no eligible host: an error on the field, no lab."""
        Host.objects.update(status=Host.Status.OFFLINE)
        response = self.client.post("/labs/new", {"name": "auto-lab", "host": "auto"}, **HTMX)
        self.assertContains(response, "No host can take the lab now", status_code=422)
        self.assertFalse(Lab.objects.filter(name="auto-lab").exists())

    def test_api_host_left_out(self) -> None:
        """The API (``LabCrud.create``): host left out or ``auto`` is the automatic pick."""
        crud = LabCrud(self.writer)
        self.assertEqual(crud.create({"name": "api-1"}).host, self.host2)
        self.assertEqual(crud.create({"name": "api-2", "host": "auto"}).host, self.host2)
        self.assertEqual(crud.create({"name": "api-3", "host": self.host.name}).host, self.host)


class ImportTests(Fixture):
    """Import dialog (Import): the dialog, its checks and the import of the file."""

    def setUp(self) -> None:
        """Sign in as a lab user."""
        self.client.force_login(self.writer)

    def test_modal(self) -> None:
        """HTMX gets the modal; a plain GET goes back to the list."""
        response = self.client.get("/labs/import", **HTMX)
        self.assertContains(response, 'id="m-import"')
        self.assertContains(response, 'enctype="multipart/form-data"')
        self.assertRedirects(self.client.get("/labs/import"), "/", fetch_redirect_response=False)

    def test_checks(self) -> None:
        """No file, a file that is not YAML, no host: errors on their fields."""
        response = self.client.post("/labs/import", {}, **HTMX)
        self.assertContains(response, "Pick a .clab.yml file or a zip.", status_code=422)
        self.assertContains(response, "Pick a host.", status_code=422)
        upload = SimpleUploadedFile("lab.txt", b"name: x\n")
        response = self.client.post("/labs/import", {"file": upload, "host": self.host.pk}, **HTMX)
        self.assertContains(response, "Pick a .clab.yml file or a zip.", status_code=422)

    def post(self, text: str, host=None, name: str = "", **headers):
        """Post ``text`` as a ``.clab.yml`` file, with the optional lab ``name``."""
        upload = SimpleUploadedFile("lab.clab.yml", text.encode())
        data = {"file": upload, "host": (host or self.host).pk, "name": name}
        return self.client.post("/labs/import", data, **headers)

    def test_import(self) -> None:
        """A valid file creates a draft lab owned by the user and opens its page."""
        make_templates()
        response = self.post(IMPORT_FILE, **HTMX)
        lab = Lab.objects.get(name="imported")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], f"/labs/{lab.pk}/")
        self.assertEqual((lab.owner, lab.host, lab.state), (self.writer, self.host, "draft"))
        self.assertEqual(sorted(lab.nodes.values_list("name", flat=True)), ["app", "spine1"])
        self.assertEqual(lab.links.count(), 1)
        self.assertEqual(
            messages_of(response),
            [
                "Check the imported lab: binds: ignored on app.",
                "Lab imported imported as draft",
            ],
        )
        # The router gets the default SSH forward of its template, as in the studio.
        self.assertTrue(lab.port_forwards.filter(node__name="spine1", node_port=22).exists())

    def test_import_warning_toast_is_amber(self) -> None:
        """The "Check the imported lab" message is a warning toast, not a success one."""
        make_templates()
        self.post(IMPORT_FILE, **HTMX)
        page = self.client.get(f"/labs/{Lab.objects.get(name='imported').pk}/")
        html = page.content.decode()
        self.assertIn('<span class="ok warn">', html)
        self.assertIn("#i-alert", html.split('class="ok warn"')[1][:200])

    def test_import_full_page(self) -> None:
        """Without HTMX the import redirects to the lab page."""
        make_templates()
        response = self.post(IMPORT_FILE)
        lab = Lab.objects.get(name="imported")
        self.assertRedirects(response, f"/labs/{lab.pk}/", fetch_redirect_response=False)

    def test_unknown_kind_refused(self) -> None:
        """Nodes whose kind matches no template refuse the import, named in the modal."""
        make_templates()
        response = self.post(IMPORT_FILE.replace("kind: linux", "kind: juniper_vmx"), **HTMX)
        self.assertContains(response, "1 node cannot be imported", status_code=422)
        self.assertContains(response, "app uses the kind juniper_vmx", status_code=422)
        self.assertContains(response, "callout--danger", status_code=422)
        self.assertFalse(Lab.objects.filter(name="imported").exists())
        response = self.post(IMPORT_FILE.replace("kind: linux", "kind: juniper_vmx"))
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertIn("1 node cannot be imported", messages_of(response)[0])

    def test_not_a_topology(self) -> None:
        """A file that is not a topology is refused in the modal."""
        response = self.post("name: x\ntopology: {}\n", **HTMX)
        self.assertContains(response, "The file has no nodes", status_code=422)
        self.assertEqual(Lab.objects.count(), 2)

    def test_name_taken_on_the_host(self) -> None:
        """The name of the file must be free on the chosen host."""
        make_templates()
        response = self.post(IMPORT_FILE.replace("name: imported", "name: dc-fabric"), **HTMX)
        self.assertContains(response, "The name dc-fabric cannot be used", status_code=422)
        self.assertContains(response, "Type another name above.", status_code=422)
        self.assertEqual(Lab.objects.filter(name="dc-fabric").count(), 1)
        # The name field fixes the clash without editing the file; a bad one is on the field.
        response = self.post(
            IMPORT_FILE.replace("name: imported", "name: dc-fabric"), name="dc-fabric", **HTMX
        )
        self.assertContains(response, 'class="invalid-feedback"', status_code=422)
        self.assertRegex(response.content.decode(), r'<input[^>]*name="name"[^>]*is-invalid')
        response = self.post(
            IMPORT_FILE.replace("name: imported", "name: dc-fabric"), name="dc-fabric-2", **HTMX
        )
        self.assertEqual(response.status_code, 204)
        self.assertTrue(Lab.objects.filter(name="dc-fabric-2", host=self.host).exists())
        response = self.post(
            IMPORT_FILE.replace("name: imported", "name: dc-fabric"), host=self.host2, **HTMX
        )
        self.assertEqual(response.status_code, 204)

    def test_blocking_topology_error(self) -> None:
        """A topology the database cannot store is refused, and no lab is created."""
        make_templates()
        text = IMPORT_FILE.replace("spine1:", "app:", 1)
        text = text.replace('["spine1:e1-1", "app:eth1"]', '["app:e1-1", "app:eth1"]')
        response = self.post(text, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(Lab.objects.filter(name="imported").exists())

    def test_file_without_name(self) -> None:
        """No ``name:`` in the file: the typed name is used, else the error is on the field."""
        make_templates()
        text = IMPORT_FILE.replace("name: imported\n", "")
        self.assertNotIn("name: imported", text)
        response = self.post(text, **HTMX)
        self.assertContains(
            response, "The file has no top-level name. Type a lab name.", status_code=422
        )
        self.assertRegex(response.content.decode(), r'<input[^>]*name="name"[^>]*is-invalid')
        response = self.post(text, name="noname-imp", **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertTrue(Lab.objects.filter(name="noname-imp", host=self.host).exists())

    def test_not_utf8(self) -> None:
        """A binary or empty file is refused, visibly, on the file field."""
        upload = SimpleUploadedFile("lab.clab.yml", b"\xff\xfe\x00")
        response = self.client.post("/labs/import", {"file": upload, "host": self.host.pk}, **HTMX)
        # Shown whatever the classes of the preserved file input (hx-preserve).
        self.assertContains(
            response,
            '<div class="invalid-feedback d-block">The file is not UTF-8 text.</div>',
            status_code=422,
        )
        upload = SimpleUploadedFile("lab.clab.yml", b"")
        response = self.client.post("/labs/import", {"file": upload, "host": self.host.pk}, **HTMX)
        self.assertContains(
            response,
            '<div class="invalid-feedback d-block">The submitted file is empty.</div>',
            status_code=422,
        )

    def test_viewer_cannot_import(self) -> None:
        """Viewers get 403 on the POST."""
        self.client.force_login(self.viewer)
        self.assertEqual(self.post(IMPORT_FILE, **HTMX).status_code, 403)


class DetailTests(Fixture):
    """The lab page and its tabs."""

    def test_full_page_and_tabs(self) -> None:
        """Each tab renders in the full page and as an HTMX fragment."""
        self.client.force_login(self.owner)
        for tab, marker in (
            ("nodes", "No node yet"),
            ("topology", "The topology is empty"),
            ("settings", "Management network"),
        ):
            with self.subTest(tab=tab):
                response = self.client.get(self.url() + f"?tab={tab}")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "<html")
                self.assertContains(response, marker)
                self.assertContains(
                    response,
                    f'class="tab active" aria-selected="true" role="tab" href="?tab={tab}"',
                )
                self.assertContains(response, 'aria-selected="false" role="tab" href="?tab=map"')
                fragment = self.client.get(self.url() + f"?tab={tab}", **TAB)
                self.assertNotContains(fragment, "<html")
                self.assertContains(fragment, marker)
                self.assertEqual(fragment["Vary"], "HX-Request, Cookie")

    def test_tab_turns_active_only_on_success(self) -> None:
        """A tab click answered 403 or 404 leaves the open tab active: the tabs are [data-tabs],
        whose handler in static/js/main.js waits for a 2xx answer."""
        self.client.force_login(self.owner)
        page = self.client.get(self.url()).content.decode()
        self.assertIn('<div class="tabs" role="tablist" data-tabs>', page)
        self.assertNotIn("take .active", page)

    def test_default_tab(self) -> None:
        """An unknown tab falls back to Nodes."""
        self.client.force_login(self.owner)
        response = self.client.get(self.url() + "?tab=bogus")
        self.assertContains(response, "No node yet")

    def test_header(self) -> None:
        """State, host, owner, node count, subnet, pending forwards, read-only chip."""
        deploy(self.lab)
        Lab.objects.filter(pk=self.lab.pk).update(mgmt_subnet="172.20.3.0/24")
        node = make_node(self.lab, make_app_template(), "app1")
        PortForward.objects.create(lab=self.lab, node=node, node_port=80, host_port=20080)
        self.client.force_login(self.reader)
        html = self.client.get(self.url()).content.decode()
        self.assertIn('<span class="badge--green">Running</span>', html)
        self.assertIn("172.20.3.0/24", html)
        self.assertIn("<b>1</b> node", html)
        self.assertIn("1 port forward change not applied", html)
        self.assertIn("Read-only access", html)

    def test_header_open_studio(self) -> None:
        """Open studio sits in the head: editable for a writer on a stopped lab, else read-only."""
        studio = f'href="/labs/{self.lab.pk}/studio" data-action="open-studio"'
        self.client.force_login(self.owner)
        html = self.client.get(self.url()).content.decode()
        self.assertIn(studio + ">", html)
        self.assertNotIn("Open studio (read-only)", html)
        deploy(self.lab)
        html = self.client.get(self.url()).content.decode()
        self.assertIn(studio + ' title="Read-only while the lab is running', html)
        self.assertIn("Open studio (read-only)", html)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.client.force_login(self.reader)
        html = self.client.get(self.url()).content.decode()
        self.assertIn(studio + ' title="Read-only access', html)

    def test_degraded_callout(self) -> None:
        """A degraded lab says which nodes are not running and when the drift was found."""
        template = make_app_template()
        make_node(self.lab, template, "app1", runtime_state="running", container_id="c1")
        make_node(self.lab, template, "app2", runtime_state="exited", container_id="c2")
        make_node(self.lab, template, "app3")
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(self.url()), "degraded-callout")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEGRADED)
        self.lab.operations.create(
            kind="state_refresh", status="succeeded", summary="app2 exited, lab degraded"
        )
        html = self.client.get(self.url()).content.decode()
        self.assertIn("Lab degraded: app2, app3 are not running", html)
        self.assertIn("The container <code>clab-dc-fabric-app2</code> is exited.", html)
        self.assertIn("app3 has no container on the host.", html)
        self.assertIn("Found by the state refresh", html)

        # Containers found while the lab was stopped: every node runs, the summary says why.
        self.lab.nodes.update(runtime_state="running", container_id="c")
        self.lab.operations.create(
            kind="state_refresh",
            status="succeeded",
            summary="containers found while the lab is stopped: app1, lab degraded",
        )
        html = self.client.get(self.url()).content.decode()
        self.assertIn("<b>Lab degraded</b>", html)
        self.assertIn("Containers found while the lab is stopped: app1, lab degraded.", html)

    def test_host_offline_callout(self) -> None:
        """Host offline: one callout says so, since when and the last known state, instead of
        a degraded banner that would blame the nodes."""
        from datetime import timedelta

        from django.utils import timezone

        make_node(self.lab, make_app_template(), "app3")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEGRADED)
        Host.objects.filter(pk=self.lab.host_id).update(
            status=Host.Status.OFFLINE, last_seen_at=timezone.now() - timedelta(minutes=5)
        )
        self.client.force_login(self.owner)
        html = self.client.get(self.url()).content.decode()
        self.assertIn('id="host-offline-callout"', html)
        self.assertIn(f"Host {self.lab.host.name} is offline since ", html)
        self.assertIn("(5 min ago): the lab state is unknown", html)
        self.assertIn("Last known state: degraded.", html)
        self.assertIn("Force stop marks the lab stopped now", html)
        self.assertNotIn("degraded-callout", html)
        self.assertNotIn("is not running", html)
        # A reader is told the same, without the Force stop he cannot use.
        self.client.force_login(self.reader)
        html = self.client.get(self.url()).content.decode()
        self.assertIn('id="host-offline-callout"', html)
        self.assertNotIn("Force stop marks", html)

    def test_read_only_wording(self) -> None:
        """A reader is not told to redeploy or to stop the lab; a writer is."""
        deploy(self.lab)
        node = make_node(self.lab, make_app_template(), "app1")
        PortForward.objects.create(
            lab=self.lab,
            node=node,
            node_port=80,
            host_port=20080,
            status=PortForward.Status.PENDING_ADD,
        )
        for user, writes in ((self.owner, True), (self.reader, False)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                access = self.client.get(self.url() + "?tab=access").content.decode()
                settings = self.client.get(self.url() + "?tab=settings").content.decode()
                self.assertEqual("or now by redeploying the lab" in access, writes)
                self.assertEqual("Stop the lab, change it" in settings, writes)
                self.assertEqual("when someone with write access redeploys" in access, not writes)

    def test_subnet_not_allocated(self) -> None:
        """A draft without subnet: empty fields, the help text says when it comes."""
        Lab.objects.filter(pk=self.lab.pk).update(mgmt_subnet="")
        self.client.force_login(self.owner)
        html = self.client.get(self.url() + "?tab=settings").content.decode()
        self.assertIn("Not allocated yet: the first start picks it from the lab-host-1 pool", html)
        self.assertNotIn('placeholder="Allocated at first start"', html)
        self.assertNotIn('placeholder="First address of the subnet"', html)

    def test_degraded_callout_reaches_an_open_page(self) -> None:
        """A page opened while the lab ran gets the callout when the lab turns degraded."""
        template = make_app_template()
        make_node(self.lab, template, "app1", runtime_state="running", container_id="c1")
        make_node(self.lab, template, "app2", runtime_state="running", container_id="c2")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.client.force_login(self.owner)
        live = f"/labs/{self.lab.pk}/live"
        self.assertEqual(self.client.get(live, {"seen": "running.0"}, **HTMX).status_code, 204)
        self.lab.nodes.filter(name="app2").update(runtime_state="exited")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEGRADED)
        response = self.client.get(live, {"seen": "running.0"}, **HTMX)
        self.assertContains(response, "Lab degraded: app2 is not running")
        self.assertContains(response, "The container <code>clab-dc-fabric-app2</code> is exited.")

    def test_nodes_tab(self) -> None:
        """Nodes show category, image, state, address, boot config, volumes and access."""
        app = make_app_template()
        node = make_node(self.lab, app, "grafana", mgmt_mode="fixed", mgmt_ipv4="172.20.3.41")
        NodeVolume.objects.create(node=node, name="data", path="/var/lib/grafana")
        PortForward.objects.create(
            lab=self.lab,
            node=node,
            node_port=3000,
            host_port=20300,
            status=PortForward.Status.DEPLOYED,
        )
        make_node(self.lab, app, "probe", mgmt_on=False)
        self.client.force_login(self.owner)
        html = self.client.get(self.url() + "?tab=nodes", **TAB).content.decode()
        # The image stays on one line under the template, cut by labs.css with the full
        # reference on hover, so the table and its row actions fit a 1440 px window.
        self.assertIn(
            '<div class="p2-desc p2-mono lab-image-cell" title="grafana/grafana:12.1.0">'
            "grafana/grafana:12.1.0</div>",
            html,
        )
        self.assertIn('<td class="lab-row-actions">', html)  # sticks to the right edge
        self.assertNotIn("<th>Category</th>", html)  # with the template: "App · Grafana"
        self.assertNotIn("<th>Access</th>", html)  # the forwarded ports under the address
        self.assertIn('172.20.3.41</span> <span class="badge--blue">fixed</span>', html)
        self.assertIn("Not on the management network", html)
        self.assertIn('<code title="/var/lib/grafana">data</code>', html)
        self.assertIn("not created yet", html)
        self.assertIn(":20300", html)
        self.assertIn('<span class="badge--gray">Not deployed</span>', html)
        # The port copies the whole access string (Nodes table).
        self.assertIn('data-copy="lab-host-1.example.com:20300"', html)
        # Restart per node, offered while the lab runs.
        self.assertNotIn('data-action="restart-node"', html)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        html = self.client.get(self.url() + "?tab=nodes", **TAB).content.decode()
        self.assertIn(f'restart-node?node={node.pk}"', html)

    def test_topology_read_only_when_deployed(self) -> None:
        """The Topology tab says the topology is locked while the lab is deployed."""
        self.client.force_login(self.owner)
        html = self.client.get(self.url() + "?tab=topology", **TAB).content.decode()
        self.assertNotIn("read-only while the lab is deployed", html)
        deploy(self.lab)
        html = self.client.get(self.url() + "?tab=topology", **TAB).content.decode()
        self.assertIn("read-only while the lab is deployed", html)

    def test_topology_tab_shows_the_generated_file(self) -> None:
        """The Topology tab shows the .clab.yml with its download button."""
        make_node(
            self.lab, make_app_template(), "grafana", mgmt_mode="fixed", mgmt_ipv4="172.20.3.41"
        )
        self.client.force_login(self.reader)
        html = self.client.get(self.url() + "?tab=topology", **TAB).content.decode()
        self.assertIn("name: dc-fabric", html)
        self.assertIn("mgmt-ipv4: 172.20.3.41", html)
        self.assertIn(f'href="/labs/{self.lab.pk}/clab.yml"', html)
        self.assertIn("Download .clab.yml", html)

    def test_download_clab_yaml(self) -> None:
        """Read access downloads the file; no access gets 404."""
        make_node(self.lab, make_app_template(), "grafana")
        self.client.force_login(self.reader)
        response = self.client.get(self.url("clab.yml"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="dc-fabric.clab.yml"'
        )
        self.assertIn("application/yaml", response["Content-Type"])
        self.assertIn(b"    grafana:\n      kind: linux\n", response.content)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(self.url("clab.yml")).status_code, 404)

    def test_settings_read_only(self) -> None:
        """Read-only users see the settings as a summary, not a greyed form; writers get the
        forms."""
        self.client.force_login(self.reader)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn('id="lab-settings-summary"', html)
        self.assertIn('id="lab-network-summary"', html)
        self.assertIn("A user with write access to this lab changes its settings.", html)
        self.assertIn('<dd class="ns-mono">dc-fabric</dd>', html)
        self.assertNotIn("<fieldset", html)
        self.assertNotIn(">Save</button>", html)
        self.client.force_login(self.writer)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertNotIn('id="lab-settings-summary"', html)
        self.assertIn(">Save</button>", html)


class SettingsTests(Fixture):
    """The General and Management network forms of the Settings tab."""

    def setUp(self) -> None:
        """Sign in as a user with a read-write share."""
        self.client.force_login(self.writer)

    def test_save(self) -> None:
        """Name, description, tags and the image setting are saved; HTMX reloads the tab."""
        data = {
            "name": "dc-fabric-2",
            "description": "New",
            "tags": "a, b",
            "update_images_at_start": "on",
        }
        response = self.client.post(self.url("settings"), data, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url() + "?tab=settings")
        self.lab.refresh_from_db()
        self.assertEqual(
            (self.lab.name, self.lab.description, self.lab.tags, self.lab.update_images_at_start),
            ("dc-fabric-2", "New", ["a", "b"], True),
        )

    def test_invalid(self) -> None:
        """An invalid name comes back in the tab with 422; nothing is saved."""
        response = self.client.post(self.url("settings"), {"name": "bad name"}, **HTMX)
        self.assertContains(response, "Use letters, digits and - only.", status_code=422)
        self.assertContains(response, "The settings were not saved", status_code=422)
        self.assertNotContains(response, "<html", status_code=422)
        response = self.client.post(self.url("settings"), {"name": "bad name"})
        self.assertContains(response, "<html", status_code=422)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.name, "dc-fabric")

    def test_rename_refused_when_deployed(self) -> None:
        """Any state but draft and stopped refuses a new name with the reason."""
        for state in (Lab.State.RUNNING, Lab.State.FAILED, Lab.State.PAUSED, Lab.State.DEPLOYING):
            with self.subTest(state=state):
                Lab.objects.filter(pk=self.lab.pk).update(state=state)
                data = {"name": "renamed", "description": "Not saved", "tags": ""}
                response = self.client.post(self.url("settings"), data, **HTMX)
                label = Lab.State(state).label.lower()
                self.assertContains(response, f"A {label} lab cannot be renamed", status_code=422)
                self.assertContains(response, "Stop the lab to rename it.", status_code=422)
                self.lab.refresh_from_db()
                self.assertEqual((self.lab.name, self.lab.description), ("dc-fabric", ""))

    def test_other_settings_save_when_deployed(self) -> None:
        """A deployed lab saves its other settings when the name is not posted, or unchanged."""
        deploy(self.lab)
        cases = (
            {"description": "One"},
            {"name": "dc-fabric", "description": "Two"},
            # The field strips the name: padding is the same name, not a rename.
            {"name": "  dc-fabric \t", "description": "Three"},
        )
        for data in cases:
            with self.subTest(data=data):
                response = self.client.post(self.url("settings"), {"tags": "", **data})
                self.assertRedirects(
                    response, self.url() + "?tab=settings", fetch_redirect_response=False
                )
                self.lab.refresh_from_db()
                self.assertEqual(
                    (self.lab.name, self.lab.description), ("dc-fabric", data["description"])
                )
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_rename_after_destroy(self) -> None:
        """A lab stopped with Destroy can be renamed again."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        response = self.client.post(self.url("settings"), {"name": "dc-fabric-2", "tags": ""})
        self.assertEqual(response.status_code, 302)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.name, "dc-fabric-2")

    def test_name_field_disabled_with_hint(self) -> None:
        """The Settings tab of a deployed lab shows the name disabled, with why."""
        deploy(self.lab)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertRegex(html, r'<input type="text" name="name" value="dc-fabric"[^>]* disabled')
        self.assertIn("A running lab cannot be renamed", html)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertNotRegex(html, r'<input type="text" name="name"[^>]* disabled')

    def test_rename_refused_when_start_begins_after_the_check(self) -> None:
        """A start that begins between the form check and the save still refuses the rename."""
        lab = Lab.objects.get(pk=self.lab.pk)
        lab.name = "renamed"
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        with self.assertRaisesMessage(RenameRefused, "A deploying lab cannot be renamed"):
            update_lab(lab)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.name, "dc-fabric")

    def test_get_goes_to_tab(self) -> None:
        """The form URLs opened directly go to the Settings tab."""
        for suffix in ("settings", "network", "shares/add"):
            with self.subTest(suffix=suffix):
                response = self.client.get(self.url(suffix))
                self.assertRedirects(
                    response, self.url() + "?tab=settings", fetch_redirect_response=False
                )

    def test_network(self) -> None:
        """Outbound access is saved while the lab is stopped, refused once deployed."""
        response = self.client.post(self.url("network"), {}, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.lab.refresh_from_db()
        self.assertFalse(self.lab.mgmt_outbound)
        deploy(self.lab)
        response = self.client.post(self.url("network"), {"mgmt_outbound": "on"}, **HTMX)
        self.assertContains(
            response, "Stop the lab to change its management network", status_code=422
        )
        self.lab.refresh_from_db()
        self.assertFalse(self.lab.mgmt_outbound)


class ShareTests(Fixture):
    """Shares of the Settings tab: the owner adds, changes and removes them."""

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def test_not_shared_is_helper_text(self) -> None:
        """No share: the empty state is small helper text, as the panel's first line."""
        self.lab.shares.all().delete()
        page = self.client.get(self.url() + "?tab=settings", **TAB)
        self.assertContains(page, '<p class="form-text">Not shared yet: only the owner')

    def test_add_user_and_team(self) -> None:
        """The owner shares with a user and a team; HTMX gets the panel and a toast."""
        team = make_team("Network team", self.stranger)
        response = self.client.post(
            self.url("shares/add"),
            {"target": f"user:{self.stranger.pk}", "access": "write"},
            **HTMX,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="lab-shares"')
        trigger = json.loads(response["HX-Trigger"])
        self.assertEqual(trigger["notify"]["message"], "Lab shared with stranger")
        share = self.lab.shares.get(user=self.stranger)
        self.assertEqual(share.access, LabShare.Access.WRITE)
        response = self.client.post(
            self.url("shares/add"), {"target": f"team:{team.pk}", "access": "read"}, **HTMX
        )
        self.assertContains(response, "Network team · 1 member")
        self.assertTrue(self.lab.shares.filter(team=team).exists())

    def test_add_refused(self) -> None:
        """The owner, a user already shared, an unknown target: refused with 422.

        The error shows on the field only, without a toast.
        """
        for target in (f"user:{self.owner.pk}", f"user:{self.reader.pk}", "user:999", "x", ""):
            with self.subTest(target=target):
                response = self.client.post(
                    self.url("shares/add"), {"target": target, "access": "read"}, **HTMX
                )
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("HX-Trigger", response)
                self.assertContains(response, "lab-share-error", status_code=422)
        self.assertEqual(self.lab.shares.count(), 3)

    def test_change_and_remove(self) -> None:
        """The access of a share changes; a share is removed."""
        share = self.lab.shares.get(user=self.reader)
        self.client.post(self.url(f"shares/{share.pk}/access"), {"access": "write"}, **HTMX)
        share.refresh_from_db()
        self.assertEqual(share.access, LabShare.Access.WRITE)
        response = self.client.post(self.url(f"shares/{share.pk}/remove"))
        self.assertRedirects(response, self.url() + "?tab=settings", fetch_redirect_response=False)
        self.assertEqual(messages_of(response), ["Share with reader removed"])
        self.assertFalse(LabShare.objects.filter(pk=share.pk).exists())

    def test_everyone_mode(self) -> None:
        """The owner opens the lab to everyone at a level, then back to the selected users;
        the user shares stay."""
        page = self.client.get(self.url() + "?tab=settings", **TAB)
        self.assertContains(
            page, 'value="selected" class="form-check-input" id="share-mode_0" required checked'
        )
        url = self.url("shares/everyone")
        response = self.client.post(url, {"mode": "everyone", "everyone_access": "write"}, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response["HX-Trigger"])["notify"]["message"],
            "Everyone now has read-write access",
        )
        self.assertContains(response, "keep their own level when it is higher")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.everyone_access, "write")
        self.assertEqual(effective_access(self.stranger, self.lab), LabShare.Access.WRITE)
        self.assertEqual(effective_access(self.viewer, self.lab), LabShare.Access.READ)
        response = self.client.post(url, {"mode": "selected", "everyone_access": "write"})
        self.assertRedirects(response, self.url() + "?tab=settings", fetch_redirect_response=False)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.everyone_access, "")
        self.assertIsNone(effective_access(self.stranger, self.lab))
        self.assertEqual(self.lab.shares.count(), 3)

    def test_everyone_mode_refused(self) -> None:
        """A write share cannot change the access choice; a bad mode is refused."""
        url = self.url("shares/everyone")
        self.client.force_login(self.writer)
        response = self.client.post(url, {"mode": "everyone", "everyone_access": "admin"}, **HTMX)
        self.assertEqual(response.status_code, 403)
        self.client.force_login(self.owner)
        response = self.client.post(url, {"mode": "all"}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.everyone_access, "")

    def test_everyone_shown_read_only(self) -> None:
        """Without admin access the panel says who opens the lab, without the form."""
        Lab.objects.filter(pk=self.lab.pk).update(everyone_access="read")
        self.client.force_login(self.reader)
        page = self.client.get(self.url() + "?tab=settings", **TAB)
        self.assertContains(page, "Everyone: Read-only.")
        self.assertNotContains(page, 'hx-post="' + self.url("shares/everyone"))

    def test_viewer_settings_suggest_no_duplicate(self) -> None:
        """A viewer cannot duplicate: the Host field does not tell them to."""
        self.client.force_login(self.viewer)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn("lab-settings-summary", html)
        self.assertNotIn("duplicate it", html)
        # A reader cannot either: duplicate needs write access.
        self.client.force_login(self.reader)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertNotIn("duplicate it", html)
        self.client.force_login(self.owner)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn("duplicate it</a> onto another host", html)

    def test_viewer_sees_no_git_form_without_repository(self) -> None:
        """No repository: a viewer reads that none is linked, not an example URL."""
        self.client.force_login(self.viewer)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn("No Git repository is linked to this lab.", html)
        self.assertNotIn("git@gitlab.example.com", html)
        self.assertNotIn('id="git-url"', html)
        self.client.force_login(self.owner)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn('id="git-url"', html)
        self.assertNotIn("No Git repository is linked", html)

    def test_remove_asks_first(self) -> None:
        """The x opens a confirmation naming the share; its POST closes it."""
        share = self.lab.shares.get(user=self.reader)
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn(f'hx-get="/labs/{self.lab.pk}/shares/{share.pk}/remove"', html)
        response = self.client.get(self.url(f"shares/{share.pk}/remove"), **HTMX)
        self.assertContains(response, 'id="m-share-remove"')
        self.assertTrue(LabShare.objects.filter(pk=share.pk).exists())
        response = self.client.post(self.url(f"shares/{share.pk}/remove"), **HTMX)
        self.assertIn("close-modal", json.loads(response["HX-Trigger"]))
        self.assertFalse(LabShare.objects.filter(pk=share.pk).exists())

    def test_viewer_share_reads_read_only(self) -> None:
        """A viewer never gets write access: the row says so instead of Read-write."""
        share = self.lab.shares.get(user=self.viewer)
        share.access = LabShare.Access.WRITE
        share.save()
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn("Viewer: read-only", html)
        self.assertNotIn(f'action="/labs/{self.lab.pk}/shares/{share.pk}/access"', html)
        modal = self.client.get(self.url(f"shares/{share.pk}/remove"), **HTMX)
        self.assertContains(modal, "User · viewer: read-only")
        self.assertNotContains(modal, "read-write")

    def test_removing_own_last_access_leaves_the_lab(self) -> None:
        """An admin share removing itself goes to the lab list with a toast, not a stale panel."""
        share = LabShare.objects.create(
            lab=self.lab, user=self.stranger, access=LabShare.Access.ADMIN
        )
        self.client.force_login(self.stranger)
        response = self.client.post(self.url(f"shares/{share.pk}/remove"), **HTMX)
        self.assertEqual(response["HX-Redirect"], "/")
        self.assertNotIn("lab-shares", response.content.decode())
        self.assertEqual(
            messages_of(response),
            ["Share with stranger removed: you no longer have access to this lab"],
        )
        self.assertFalse(LabShare.objects.filter(pk=share.pk).exists())
        share = LabShare.objects.create(
            lab=self.lab, user=self.stranger, access=LabShare.Access.ADMIN
        )
        response = self.client.post(self.url(f"shares/{share.pk}/remove"))
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_lowering_own_admin_share_reloads_settings(self) -> None:
        """An admin share left with write access (lowered, or a team share) reloads Settings."""
        team = make_team("Network team", self.stranger)
        LabShare.objects.create(lab=self.lab, team=team, access=LabShare.Access.READ)
        share = LabShare.objects.create(
            lab=self.lab, user=self.stranger, access=LabShare.Access.ADMIN
        )
        self.client.force_login(self.stranger)
        settings = self.url() + "?tab=settings"
        response = self.client.post(
            self.url(f"shares/{share.pk}/access"), {"access": "write"}, **HTMX
        )
        self.assertEqual(response["HX-Redirect"], settings)
        self.assertEqual(messages_of(response), ["stranger now has read-write access"])
        share.access = LabShare.Access.ADMIN
        share.save()
        response = self.client.post(self.url(f"shares/{share.pk}/remove"), **HTMX)
        self.assertEqual(response["HX-Redirect"], settings)
        html = self.client.get(settings, **TAB).content.decode()
        self.assertNotIn(f'action="/labs/{self.lab.pk}/shares/add"', html)

    def test_share_of_another_lab(self) -> None:
        """A share id of another lab is a 404."""
        foreign = LabShare.objects.create(lab=self.other, user=self.owner)
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(self.url(f"shares/{foreign.pk}/remove"))
        self.assertEqual(response.status_code, 404)

    def test_admin_manages_shares(self) -> None:
        """An administrator changes the shares of any lab."""
        self.client.force_login(self.admin)
        response = self.client.post(
            self.url("shares/add"), {"target": f"user:{self.stranger.pk}", "access": "read"}, **HTMX
        )
        self.assertEqual(response.status_code, 200)

    def test_candidates(self) -> None:
        """The add select offers users with a role not shared yet, and teams."""
        make_user("waiting", None)
        make_team("Prelude dev")
        html = self.client.get(self.url() + "?tab=settings", **TAB).content.decode()
        self.assertIn(f'value="user:{self.stranger.pk}"', html)
        self.assertNotIn(f'value="user:{self.reader.pk}"', html)
        self.assertNotIn(f'value="user:{self.owner.pk}"', html)
        self.assertNotIn(">waiting<", html)
        self.assertIn(">Prelude dev<", html)
