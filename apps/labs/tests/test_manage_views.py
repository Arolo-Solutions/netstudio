"""Duplicate, delete, clear a volume: dialogs and POST views."""

import re

from django.contrib.messages import get_messages
from django.urls import reverse

from apps.accounts.roles import Role
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services.topology import save_topology, validate
from apps.labs.tests.helpers import HTMX, make_host, make_team, make_user
from apps.labs.tests.test_lifecycle_views import TAB, triggers
from apps.labs.tests.topology_data import load_images, node, payload
from apps.operations.models import Job, Operation
from apps.operations.services import force_stop_lab, start_lab
from apps.operations.tests.test_labs import LabTestCase


def app_topology() -> dict:
    """A router with a forward and an app with a volume, all new."""
    forward = {"id": "new-4", "node_port": 22, "protocol": "tcp", "host_port": None}
    volume = {"id": "new-3", "name": "data", "path": "/data"}
    return payload(
        [
            node("new-1", "spine1", forwards=[forward]),
            node("new-2", "app1", "linux", volumes=[volume]),
        ]
    )


class ManageFixture(LabTestCase):
    """Alice's stopped-once lab with an app volume on the host; bob reads it."""

    def setUp(self) -> None:
        """Replace the topology, mark the volume created with a size, sign alice in."""
        super().setUp()
        save_topology(self.lab, app_topology(), self.user, self.lab.topology_version)
        self.lab.refresh_from_db()
        self.volume = self.lab.volumes.get()
        NodeVolume.objects.filter(pk=self.volume.pk).update(
            created_on_host_at=self.lab.created_at, size_bytes=1400 * 1024 * 1024
        )
        self.volume.refresh_from_db()
        self.bob = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=self.bob, access=LabShare.Access.READ)
        self.client.force_login(self.user)

    def url(self, name: str, *args) -> str:
        """Return the URL ``labs:<name>`` of the lab."""
        return reverse(f"labs:{name}", args=[self.lab.pk, *args])


class DuplicateViewTests(ManageFixture):
    """``/labs/<id>/duplicate``."""

    def test_dialog(self) -> None:
        """Name and host proposed, the same host marked; the volume callout names the app."""
        response = self.client.get(self.url("duplicate"), **HTMX)
        self.assertContains(response, 'id="m-duplicate"')
        self.assertContains(response, 'value="dc-fabric-copy"')
        self.assertContains(response, "(same host)")
        self.assertContains(response, "<code>app1</code> starts with empty volumes")
        self.assertRedirects(self.client.get(self.url("duplicate")), self.url("detail"))

    def test_dialog_same_host_selected_or_explained(self) -> None:
        """The lab's host is selected; in maintenance it cannot be, and the dialog says why."""
        response = self.client.get(self.url("duplicate"), **HTMX)
        self.assertContains(response, f'<option value="{self.host.pk}" selected>')
        self.assertNotContains(response, 'id="duplicate-same-closed"')
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.MAINTENANCE)
        response = self.client.get(self.url("duplicate"), **HTMX)
        self.assertNotContains(response, " selected>")
        self.assertContains(response, "lab-host-1 takes no new lab (maintenance): pick another")

    def test_duplicate_on_another_host(self) -> None:
        """The copy is a draft on the chosen host, opened on its page."""
        NodeConfig.objects.create(
            node=self.lab.nodes.get(name="spine1"),
            version=3,
            content="cfg",
            sha256="1" * 64,
            origin="manual",
        )
        other = make_host("lab-host-2", status=Host.Status.ONLINE)
        load_images(other)
        response = self.client.post(
            self.url("duplicate"), {"name": "fabric-2", "host": other.pk}, **HTMX
        )
        copy = Lab.objects.get(name="fabric-2")
        self.assertEqual(response["HX-Redirect"], reverse("labs:detail", args=[copy.pk]))
        self.assertEqual((copy.host, copy.owner, copy.state), (other, self.user, Lab.State.DRAFT))
        self.assertEqual(sorted(copy.nodes.values_list("name", flat=True)), ["app1", "spine1"])
        volume = copy.volumes.get()
        self.assertEqual((volume.name, volume.path, volume.size_bytes), ("data", "/data", None))
        self.assertNotEqual(volume.docker_name, self.volume.docker_name)
        self.assertIsNone(volume.created_on_host_at)
        self.assertEqual(copy.port_forwards.get().node_port, 22)
        config = NodeConfig.objects.get(node__lab=copy)
        self.assertEqual((config.version, config.content), (3, "cfg"))
        self.assertFalse(copy.shares.exists())

    def test_same_host_reallocates_ports(self) -> None:
        """On the same host the copy gets another host port."""
        self.client.post(self.url("duplicate"), {"name": "fabric-2", "host": self.host.pk}, **HTMX)
        ports = PortForward.objects.filter(host=self.host).values_list("host_port", flat=True)
        self.assertEqual(len(set(ports)), 2)

    def test_running_lab_copy_leaves_out_rules_pending_removal(self) -> None:
        """A rule removed from a running lab waits for the next start: the copy has none of
        it, and a rule added again on the same port is copied once."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        rule = self.lab.port_forwards.get()
        PortForward.objects.filter(pk=rule.pk).update(status=PortForward.Status.PENDING_REMOVE)
        self.client.post(self.url("duplicate"), {"name": "fabric-2", "host": self.host.pk}, **HTMX)
        self.assertTrue(Lab.objects.filter(name="fabric-2").exists())
        self.assertFalse(PortForward.objects.filter(lab__name="fabric-2").exists())
        PortForward.objects.create(
            lab=self.lab,
            node=rule.node,
            node_port=22,
            host_port=rule.host_port + 1,
            status=PortForward.Status.PENDING_ADD,
        )
        response = self.client.post(
            self.url("duplicate"), {"name": "fabric-3", "host": self.host.pk}, **HTMX
        )
        self.assertEqual(response.status_code, 204)
        copy = Lab.objects.get(name="fabric-3")
        self.assertEqual(list(copy.port_forwards.values_list("node_port", flat=True)), [22])

    def test_fixed_address_outside_the_other_pool(self) -> None:
        """A fixed address outside the pool of the other host becomes automatic, said so."""
        Node.objects.filter(lab=self.lab, name="spine1").update(
            mgmt_mode=Node.MgmtMode.FIXED, mgmt_ipv4="172.20.9.9"
        )
        response = self.client.get(self.url("duplicate"), **HTMX)
        self.assertContains(response, "<code>spine1 172.20.9.9</code>")
        other = make_host("lab-host-2", status=Host.Status.ONLINE, mgmt_pool="172.21.0.0/16")
        load_images(other)
        response = self.client.post(
            self.url("duplicate"), {"name": "fabric-2", "host": other.pk}, **HTMX
        )
        spine = Node.objects.get(lab__name="fabric-2", name="spine1")
        self.assertEqual((spine.mgmt_mode, spine.mgmt_ipv4), (Node.MgmtMode.AUTO, None))
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("outside the lab-host-2 pool are now automatic: spine1", messages[0])
        # On the same host the address keeps its last byte in a subnet of the copy, never the
        # block the source takes at its first start.
        response = self.client.post(
            self.url("duplicate"), {"name": "fabric-3", "host": self.host.pk}, **HTMX
        )
        copy = Lab.objects.get(name="fabric-3")
        self.assertEqual(copy.mgmt_subnet, "172.20.0.0/24")
        spine = copy.nodes.get(name="spine1")
        self.assertEqual((spine.mgmt_mode, spine.mgmt_ipv4), (Node.MgmtMode.FIXED, "172.20.0.9"))
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("spine1 172.20.9.9 → 172.20.0.9", messages[-1])

    def test_same_host_copy_of_fixed_addresses_starts(self) -> None:
        """A copy of a started lab with a fixed address, on the same host, can start: it does
        not hold the subnet of the source."""
        Node.objects.filter(lab=self.lab, name="spine1").update(
            mgmt_mode=Node.MgmtMode.FIXED, mgmt_ipv4="172.20.0.50"
        )
        self.run_start()
        self.assertEqual(self.lab.mgmt_subnet, "172.20.0.0/24")
        self.client.post(self.url("duplicate"), {"name": "fabric-2", "host": self.host.pk}, **HTMX)
        copy = Lab.objects.get(name="fabric-2")
        self.assertEqual(copy.mgmt_subnet, "172.20.1.0/24")
        spine = copy.nodes.get(name="spine1")
        self.assertEqual(spine.mgmt_ipv4, "172.20.1.50")
        self.assertEqual(validate(copy).blocking, [])
        start_lab(copy, self.user)
        copy.refresh_from_db()
        self.assertEqual(copy.state, Lab.State.DEPLOYING)

    def test_errors(self) -> None:
        """A name used on the host comes back on the field (422); nothing is created."""
        response = self.client.post(
            self.url("duplicate"), {"name": "dc-fabric", "host": self.host.pk}, **HTMX
        )
        self.assertContains(response, "is-invalid", status_code=422)
        self.assertEqual(Lab.objects.count(), 1)
        response = self.client.post(self.url("duplicate"), {"name": "x", "host": ""})
        self.assertRedirects(response, self.url("detail"))

    def test_viewer_role_and_read_share(self) -> None:
        """Bob reads the lab: he may not duplicate it (the copy carries the licenses), nor may
        a viewer; with a write share he may."""
        self.client.force_login(self.bob)
        response = self.client.post(
            self.url("duplicate"), {"name": "bob-copy", "host": self.host.pk}, **HTMX
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(self.url("duplicate"), **HTMX).status_code, 403)
        self.assertFalse(Lab.objects.filter(name="bob-copy").exists())
        viewer = make_user("val", Role.VIEWER)
        LabShare.objects.create(lab=self.lab, user=viewer, access=LabShare.Access.READ)
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(self.url("duplicate"), **HTMX).status_code, 403)
        LabShare.objects.filter(lab=self.lab, user=self.bob).update(access=LabShare.Access.WRITE)
        self.client.force_login(self.bob)
        response = self.client.post(
            self.url("duplicate"), {"name": "bob-copy", "host": self.host.pk}, **HTMX
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(Lab.objects.get(name="bob-copy").owner, self.bob)


class DeleteViewTests(ManageFixture):
    """``/labs/<id>/delete``."""

    def test_dialog_names_the_volumes(self) -> None:
        """The confirmation names each volume and its size."""
        response = self.client.get(self.url("delete"), **HTMX)
        self.assertContains(response, 'id="m-delete"')
        self.assertContains(response, "<code>app1:data</code>: 1.4\xa0GB")

    def test_dialog_offers_to_delete_without_an_offline_host(self) -> None:
        """Host offline with a force stop waiting: Delete is offered, says it replaces the force
        stop, and offers to delete without the host; the checkbox deletes at once."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        self.lab.refresh_from_db()
        force_stop_lab(self.lab, self.user)
        page = self.client.get(self.url("detail") + "?tab=settings")
        self.assertContains(page, 'data-action="delete"', count=2)  # menu and Settings panel
        self.assertNotContains(page, "Wait for the operation in progress to end.")
        response = self.client.get(self.url("delete"), **HTMX)
        self.assertNotContains(response, 'id="delete-refused"')
        self.assertContains(response, 'id="delete-replaces"')
        self.assertContains(response, 'name="forget"')
        response = self.client.post(self.url("delete"), {"forget": "on"}, **HTMX)
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_dialog_names_volumes_pending_removal(self) -> None:
        """A volume removed from the topology but still on the host is removed by the deletion
        too: the dialog and the Settings Delete panel name it."""
        removed = NodeVolume.objects.create(
            lab=self.lab,
            node=None,
            name="old",
            path="/old",
            docker_name=f"netstudio-{self.lab.pk}-999",
            status=NodeVolume.Status.REMOVE_PENDING,
            created_on_host_at=self.lab.created_at,
            size_bytes=2048,
        )
        text = (
            "The volume removed from the topology but still on the host goes too:"
            f" <code>{removed.docker_name}</code> (2.0\xa0KB)."
        )
        self.assertContains(self.client.get(self.url("delete"), **HTMX), text)
        settings = self.client.get(self.url("detail"), {"tab": "settings"})
        self.assertContains(settings, text)
        # Never created on the host: nothing to remove there, not named.
        NodeVolume.objects.filter(pk=removed.pk).update(created_on_host_at=None)
        self.assertNotContains(self.client.get(self.url("delete"), **HTMX), "goes too")

    def test_running_lab_dialog_says_stop_first(self) -> None:
        """A running or paused lab: the dialog says to stop it first, with no Delete button."""
        for state in (Lab.State.RUNNING, Lab.State.PAUSED):
            with self.subTest(state=state):
                Lab.objects.filter(pk=self.lab.pk).update(state=state)
                response = self.client.get(self.url("delete"), **HTMX)
                self.assertContains(response, "Stop the lab first")
                self.assertNotContains(response, 'type="submit"')
                self.assertNotContains(response, "This cannot be undone")

    def test_offline_host_notice(self) -> None:
        """The "waits for the daemon" notice shows only when something is on the host."""
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        notice = "is deleted once its daemon is back"
        self.assertContains(self.client.get(self.url("delete"), **HTMX), notice)
        NodeVolume.objects.update(created_on_host_at=None)
        self.assertNotContains(self.client.get(self.url("delete"), **HTMX), notice)

    def test_delete_draft(self) -> None:
        """A draft lab goes at once; the lab list opens with a message."""
        NodeVolume.objects.update(created_on_host_at=None)
        response = self.client.post(self.url("delete"), **HTMX)
        self.assertEqual(response["HX-Redirect"], reverse("core:home"))
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Lab dc-fabric deleted"])

    def test_delete_with_volumes_queued(self) -> None:
        """A lab with data on the host waits for its jobs (full page path)."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        response = self.client.post(self.url("delete"))
        self.assertRedirects(response, reverse("core:home"))
        operation = Operation.objects.get(kind=Operation.Kind.LAB_DELETE)
        self.assertEqual(
            list(operation.jobs.values_list("type", flat=True)),
            [Job.Type.LAB_DESTROY, Job.Type.VOLUMES_REMOVE],
        )
        self.assertTrue(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_list_marks_a_lab_waiting_for_deletion(self) -> None:
        """Host offline: the queued deletion waits; the list says "Deleting", no Start."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        start = f'href="{self.url("start")}"'
        before = self.client.get(reverse("core:home"))
        self.assertContains(before, start)
        self.assertNotContains(before, "data-rows-poll")
        self.client.post(self.url("delete"), **HTMX)
        response = self.client.get(reverse("core:home"))
        self.assertContains(
            response,
            '<span class="badge--rose" title="Deletion queued: the lab goes once lab-host-1 has'
            ' removed it" data-lab-deleting>Deleting</span>',
            html=False,
        )
        self.assertNotContains(response, start)
        # The rows reload while it waits, as for a start or a stop.
        self.assertContains(response, "data-rows-poll")
        self.client.force_login(self.bob)  # a reader sees it too
        self.assertContains(self.client.get(reverse("core:home")), "data-lab-deleting")
        # Once the host has removed it, the reloaded rows drop it and stop polling.
        Operation.objects.filter(lab=self.lab, kind=Operation.Kind.LAB_DELETE).update(
            status=Operation.Status.SUCCEEDED
        )
        Lab.objects.filter(pk=self.lab.pk).delete()
        rows = self.client.get(reverse("core:home"), HTTP_HX_TARGET="labs-table", **HTMX)
        self.assertNotContains(rows, "data-lab-deleting")
        self.assertNotContains(rows, "data-rows-poll")

    def test_rows_refresh_the_counts(self) -> None:
        """The reloaded rows carry the rail "Labs" count and the tab counts out of band, so a
        lab deleted while the list is open leaves them too, not only its row."""
        page = self.client.get(reverse("core:home"))
        self.assertContains(page, '<span class="ar-rail__count" id="rail-count-labs">1</span>')
        for scope, count in (("all", 1), ("mine", 1), ("shared", 0)):
            self.assertContains(page, f'<span class="cnt" id="scope-count-{scope}">{count}</span>')
        self.assertNotContains(page, "hx-swap-oob")

        def counts(user) -> dict[str, str]:
            """The counts the reloaded rows of ``user`` swap in, by element id."""
            self.client.force_login(user)
            rows = self.client.get(reverse("core:home"), HTTP_HX_TARGET="labs-table", **HTMX)
            found = re.findall(r'id="([a-z-]+)" hx-swap-oob="true">(\d+)</span>', rows.text)
            return dict(found)

        ids = ("rail-count-labs", "scope-count-all", "scope-count-mine", "scope-count-shared")
        self.assertEqual(counts(self.bob), dict(zip(ids, ("1", "1", "0", "1"), strict=True)))
        Lab.objects.filter(pk=self.lab.pk).delete()
        zero = dict.fromkeys(ids, "0")
        self.assertEqual(counts(self.bob), zero)
        self.assertEqual(counts(self.user), zero)

    def test_rows_refresh_the_count_tiles(self) -> None:
        """The reloaded rows also swap the four count tiles, so a lab that starts or fails
        while the list is open moves the Running or Failed tile without a full load."""

        def tile(response, kind: str) -> str:
            """The number of the ``kind`` tile (Running, Paused, Failed) in ``response``."""
            pattern = rf'<div class="k">{kind}</div><div class="n">(\d+)</div>'
            return re.search(pattern, response.text).group(1)

        page = self.client.get(reverse("core:home"))
        self.assertContains(page, '<div class="kpis kpis--4" id="lab-kpis">')
        self.assertEqual(tile(page, "Running"), "0")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        rows = self.client.get(reverse("core:home"), HTTP_HX_TARGET="labs-table", **HTMX)
        self.assertContains(rows, '<div class="kpis kpis--4" id="lab-kpis" hx-swap-oob="true">')
        self.assertEqual(tile(rows, "Running"), "1")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.FAILED)
        rows = self.client.get(reverse("core:home"), HTTP_HX_TARGET="labs-table", **HTMX)
        self.assertEqual((tile(rows, "Running"), tile(rows, "Failed")), ("0", "1"))

    def test_count_tiles_open_the_state_filter(self) -> None:
        """Running, Paused and Failed are links to the list filtered on that state, in the
        open scope; the tile of the filter in use is marked."""
        page = self.client.get(reverse("core:home"), {"scope": "mine"})
        for state in ("running", "paused", "failed"):
            self.assertContains(page, f'href="?scope=mine&amp;state={state}"')
        filtered = self.client.get(reverse("core:home"), {"scope": "all", "state": "failed"})
        self.assertContains(
            filtered,
            '<a class="kpi kpi--rose lab-kpi-link is-active" href="?scope=all&amp;state=failed"'
            ' aria-current="true"',
        )
        self.assertContains(filtered, 'aria-current="true"', count=1)

    def test_refused_and_read_only(self) -> None:
        """A running lab: error toast; bob: 403."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        response = self.client.post(self.url("delete"), **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.url("delete"), **HTMX).status_code, 403)

    def test_settings_panel_and_menu(self) -> None:
        """Settings shows the danger panel; the menu offers Duplicate and Delete."""
        response = self.client.get(self.url("detail") + "?tab=settings", **TAB)
        self.assertContains(response, "Delete the lab")
        self.assertContains(response, self.url("delete"))
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="duplicate"')
        self.assertContains(page, 'data-action="delete"')
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "Delete (stop the lab first)")
        response = self.client.get(self.url("detail") + "?tab=settings", **TAB)
        self.assertContains(response, "Stop the lab first.")


class DeleteAccessTests(ManageFixture):
    """Who may delete: the owner, administrators and admin
    shares, direct or through a team. Read and write shares see no Delete and get a 403."""

    MENU = 'data-action="delete"'
    PANEL = "Delete the lab"

    def setUp(self) -> None:
        """A draft lab with nothing on the host: a granted delete goes at once."""
        super().setUp()
        NodeVolume.objects.update(created_on_host_at=None)

    def share(self, kind: str, access: str):
        """Return a new lab user with ``access`` on the lab, directly or through a team."""
        user = make_user(f"{kind}-{access}")
        if kind == "user":
            LabShare.objects.create(lab=self.lab, user=user, access=access)
        else:
            team = make_team(f"team-{access}", user)
            LabShare.objects.create(lab=self.lab, team=team, access=access)
        return user

    def assert_delete_shown(self, shown: bool) -> None:
        """The More menu and the Settings tab offer Delete exactly when ``shown``."""
        page = self.client.get(self.url("detail"))
        settings = self.client.get(self.url("detail") + "?tab=settings", **TAB)
        check = self.assertContains if shown else self.assertNotContains
        check(page, self.MENU)
        check(settings, self.PANEL)
        check(settings, f'href="{self.url("delete")}"')

    def test_read_and_write_shares_cannot_delete(self) -> None:
        """Direct and team read or write shares: no Delete, 403 on GET and POST, lab kept."""
        for kind in ("user", "team"):
            for access in (LabShare.Access.READ, LabShare.Access.WRITE):
                with self.subTest(kind=kind, access=access):
                    self.client.force_login(self.share(kind, access))
                    self.assert_delete_shown(False)
                    for method in ("get", "post"):
                        with self.assertLogs("django.request", level="WARNING"):
                            response = getattr(self.client, method)(self.url("delete"), **HTMX)
                        self.assertEqual(response.status_code, 403)
                    self.assertTrue(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_write_share_403_says_admin_needed(self) -> None:
        """The 403 of a write share names the missing admin access; the page keeps Edit."""
        self.client.force_login(self.share("user", LabShare.Access.WRITE))
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(self.url("delete"), **HTMX)
        self.assertEqual(response["HX-Reswap"], "none")
        notify = triggers(response)["notify"]
        self.assertEqual(notify["status"], "error")
        self.assertIn("users with admin access on it can delete it", notify["message"])
        # Write access keeps every other write action, Settings save included.
        settings = self.client.get(self.url("detail") + "?tab=settings", **TAB)
        self.assertContains(settings, '<button class="btn btn-primary" type="submit">Save</button>')

    def admin_share_deletes(self, kind: str) -> None:
        """An admin share of ``kind`` sees Delete and deletes the lab."""
        self.client.force_login(self.share(kind, LabShare.Access.ADMIN))
        self.assert_delete_shown(True)
        response = self.client.get(self.url("delete"), **HTMX)
        self.assertContains(response, 'id="m-delete"')
        response = self.client.post(self.url("delete"), **HTMX)
        self.assertEqual(response["HX-Redirect"], reverse("core:home"))
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_direct_admin_share_deletes(self) -> None:
        """A direct admin share deletes the lab."""
        self.admin_share_deletes("user")

    def test_team_admin_share_deletes(self) -> None:
        """An admin share of a team deletes the lab."""
        self.admin_share_deletes("team")

    def test_owner_and_administrator_delete(self) -> None:
        """The owner (alice) and an administrator see Delete; the administrator deletes."""
        self.assert_delete_shown(True)
        self.client.force_login(make_user("root", Role.ADMINISTRATOR))
        self.assert_delete_shown(True)
        response = self.client.post(self.url("delete"), **HTMX)
        self.assertEqual(response["HX-Redirect"], reverse("core:home"))
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_viewer_with_admin_share_cannot_delete(self) -> None:
        """The viewer role only reads, even with an admin share."""
        viewer = make_user("viewer", Role.VIEWER)
        LabShare.objects.create(lab=self.lab, user=viewer, access=LabShare.Access.ADMIN)
        self.client.force_login(viewer)
        self.assert_delete_shown(False)
        with self.assertLogs("django.request", level="WARNING"):
            self.assertEqual(self.client.post(self.url("delete"), **HTMX).status_code, 403)


class ClearViewTests(ManageFixture):
    """``/labs/<id>/volumes/<vid>/clear`` and the Nodes tab."""

    def test_nodes_tab_button(self) -> None:
        """Stopped: the Clear button; running: disabled with the reason."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        response = self.client.get(self.url("detail") + "?tab=nodes", **TAB)
        self.assertContains(response, self.url("volume-clear", self.volume.pk))
        self.assertContains(response, "1.4\xa0GB")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        response = self.client.get(self.url("detail") + "?tab=nodes", **TAB)
        self.assertContains(response, "Stop the lab to clear it")
        self.client.force_login(self.bob)
        response = self.client.get(self.url("detail") + "?tab=nodes", **TAB)
        self.assertNotContains(response, "Stop the lab to clear it")

    def test_dialog_and_clear(self) -> None:
        """The dialog names the volume and its size; the clear is queued, the tab reloads."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        url = self.url("volume-clear", self.volume.pk)
        response = self.client.get(url, **HTMX)
        self.assertContains(response, "app1:data")
        self.assertContains(response, "1.4\xa0GB")
        self.assertRedirects(self.client.get(url), self.url("detail") + "?tab=nodes")
        response = self.client.post(url, **HTMX)
        events = triggers(response)
        self.assertIn("lab-action", events)
        self.assertEqual(events["notify"]["status"], "success")
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.VOLUME_CLEAR).exists())
        response = self.client.get(self.url("detail") + "?tab=nodes", **TAB)
        self.assertContains(response, "cleared, empty at next start")

    def test_refused_and_access(self) -> None:
        """Running lab: error toast; bob: 403; another lab's volume: 404."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        url = self.url("volume-clear", self.volume.pk)
        response = self.client.post(url, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.assertEqual(self.client.post(self.url("volume-clear", 999999)).status_code, 404)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(url, **HTMX).status_code, 403)
