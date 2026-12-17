"""Apply now dialog: ``apply_now_preview`` and the views of the Apply now dialog.

One test per blocking reason, the items of the dialog, and the views: dialog, redeploy, the
answers of a redeploy waiting for the user, the buttons of the Access tab, the map node panel
and the studio.
"""

from datetime import datetime, timedelta
from unittest import mock

from django.utils import timezone

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.labs.models import Lab, LabShare, NodeConfig, NodeVolume, PortForward
from apps.labs.services.apply_now import apply_now_preview
from apps.labs.services.configs import add_version
from apps.labs.services.forwards import NewForward, change_forwards
from apps.labs.tests.helpers import HTMX, make_node, make_team, make_user
from apps.operations.models import Job, Operation
from apps.operations.services import redeploy_lab, restart_node, stop_lab
from apps.operations.tests import test_redeploy
from apps.operations.tests.test_labs import run_job
from apps.operations.tests.test_redeploy import save_result


class PreviewTests(test_redeploy.RedeployTestCase):
    """What the dialog lists, item by item."""

    def test_changes_and_restart(self) -> None:
        """Pending add with its access string, pending removal; every node restarts."""
        leaf = self.lab.nodes.get(name="leaf1")
        change_forwards(self.lab, [NewForward(leaf, 830)], user=self.user)
        PortForward.objects.filter(node=leaf).update(status=PortForward.Status.PENDING_REMOVE)
        preview = apply_now_preview(self.lab)
        self.assertEqual(
            [(c.rule.node.name, c.rule.node_port, c.added) for c in preview.changes],
            [("spine1", 22, True), ("leaf1", 830, False)],
        )
        self.assertEqual(preview.changes[0].access, "ssh lab-host-1.example.com -p 20000")
        self.assertEqual(preview.node_count, 2)
        self.assertEqual(preview.changed_nodes, ["leaf1", "spine1"])
        self.assertEqual(preview.blocking, [])
        self.assertTrue(preview.can_apply)

    def test_estimate_from_the_last_start(self) -> None:
        """Duration of the last successful start."""
        start = Operation.objects.get(kind=Operation.Kind.LAB_START)
        start.started_at = timezone.now() - timedelta(minutes=6)
        start.finished_at = start.started_at + timedelta(minutes=5, seconds=10)
        start.save()
        preview = apply_now_preview(self.lab)
        self.assertTrue(preview.estimate_from_last_start)
        self.assertEqual(preview.estimate_text, "about 6 minutes")

    def test_estimate_from_boot_hints(self) -> None:
        """Never started: sum of the boot hints, VM kinds named."""
        Operation.objects.filter(kind=Operation.Kind.LAB_START).delete()
        fortigate = make_template(
            "FortiGate",
            category=Template.Category.FIREWALL,
            kind=Template.Kind.FORTINET_FORTIGATE,
            config_extraction=False,
        )
        self.spine.template = fortigate
        self.spine.save()
        preview = apply_now_preview(self.lab)
        self.assertFalse(preview.estimate_from_last_start)
        self.assertEqual(preview.estimate_seconds, 300 + 60)
        self.assertEqual(preview.vm_nodes, ["spine1"])
        self.assertEqual(preview.no_extraction, ["spine1"])
        self.assertEqual(preview.extractable, 1)

    def test_vrnetlab_kinds_boot_as_vms(self) -> None:
        """N9Kv, C8000V, OcNOS and the generic VM are vrnetlab VMs: their boot hints, named as
        VM nodes."""
        Operation.objects.filter(kind=Operation.Kind.LAB_START).delete()
        for kind, seconds in (
            (Template.Kind.CISCO_N9KV, 900),
            (Template.Kind.CISCO_C8000V, 600),
            (Template.Kind.IPINFUSION_OCNOS, 120),
            (Template.Kind.GENERIC_VM, 120),
        ):
            with self.subTest(kind=kind):
                self.spine.template = make_template(f"T {kind}", kind=kind, if_pattern="eth{n}")
                self.spine.save()
                preview = apply_now_preview(self.lab)
                self.assertEqual(preview.estimate_seconds, seconds + 60)
                self.assertEqual(preview.vm_nodes, ["spine1"])

    def test_apps_and_volumes(self) -> None:
        """Apps with the volumes they keep; an app without volume loses everything."""
        linux = self.templates["linux"]
        app = make_node(self.lab, linux, "app1")
        make_node(self.lab, linux, "app2")
        NodeVolume.objects.create(
            node=app, lab=self.lab, name="data", path="/data", docker_name="netstudio-1-1"
        )
        preview = apply_now_preview(self.lab)
        self.assertEqual(
            [(a.node.name, a.paths) for a in preview.apps],
            [
                ("app1", ["/data"]),
                ("app2", []),
            ],
        )
        self.assertEqual(preview.apps_without_volume, ["app2"])

    def test_last_extraction_failed(self) -> None:
        """Nodes whose last extraction failed are named."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), save_result(leaf1=None, spine1="x\n"))
        self.client.force_login(self.user)
        self.client.post(f"/labs/{self.lab.pk}/forwards/apply/cancel", **HTMX)
        preview = apply_now_preview(self.lab)
        self.assertEqual(preview.extraction_failed, {"leaf1": "container exited"})
        self.assertEqual(preview.older_config_count, 1)
        # No saved version: it restarts with the template configuration.
        self.assertIsNone(preview.failed_boots[0].config)
        dialog = self.client.get(f"/labs/{self.lab.pk}/forwards/apply", **HTMX)
        self.assertContains(
            dialog, "failed (container exited): it restarts with its template startup"
        )
        # A saved version: the dialog names it and its date.
        leaf1 = self.lab.nodes.get(name="leaf1")
        config = add_version(leaf1, b"hostname leaf1\n", NodeConfig.Origin.UPLOAD).config
        NodeConfig.objects.filter(pk=config.pk).update(
            created_at=timezone.make_aware(datetime(2026, 10, 14, 12))
        )
        preview = apply_now_preview(self.lab)
        self.assertEqual(preview.failed_boots[0].config.pk, config.pk)
        dialog = self.client.get(f"/labs/{self.lab.pk}/forwards/apply", **HTMX)
        self.assertContains(
            dialog,
            "The last extraction of <code>leaf1</code> failed (container exited): it restarts"
            " with its saved version v1 of 14 Oct 2026, not with its current configuration",
        )

    def test_shares(self) -> None:
        """Teams first, then users."""
        bob = make_user("bob")
        bob.first_name, bob.last_name = "Bob", "B."
        bob.save()
        LabShare.objects.create(lab=self.lab, user=bob)
        LabShare.objects.create(lab=self.lab, team=make_team("Network team"))
        self.assertEqual(apply_now_preview(self.lab).shares, ["Network team", "Bob B."])
        # Shared with everyone: named first.
        self.lab.everyone_access = LabShare.Access.READ
        preview = apply_now_preview(self.lab)
        self.assertEqual(preview.shares, ["everyone", "Network team", "Bob B."])
        self.assertEqual(
            preview.shares_sentence, "This lab is shared with everyone, Network team and Bob B."
        )

    def test_image_updates(self) -> None:
        """Listed only when the lab setting is on and a newer version is known."""
        image = self.lab.nodes.first().image_reference
        with mock.patch(
            "apps.operations.services.updates.lab_images",
            return_value=[mock.Mock(reference=image, update_available=True)],
        ):
            self.assertEqual(apply_now_preview(self.lab).image_updates, [])
            self.lab.update_images_at_start = True
            self.assertEqual(apply_now_preview(self.lab).image_updates, [image])


class BlockingTests(test_redeploy.RedeployTestCase):
    """One test per blocking reason (``apply_now_preview``)."""

    def assert_blocked(self, text: str) -> None:
        """The preview has a blocking reason containing ``text``."""
        preview = apply_now_preview(self.lab)
        self.assertFalse(preview.can_apply)
        self.assertTrue(any(text in reason for reason in preview.blocking), preview.blocking)

    def test_not_deployed(self) -> None:
        """A stopped lab."""
        self.answer(stop_lab(self.lab, self.user))
        self.assert_blocked("dc-fabric is stopped: the changes apply at the next start.")

    def test_no_change(self) -> None:
        """No pending change."""
        self.rule.delete()
        self.assert_blocked("There is no pending change to apply.")

    def test_busy(self) -> None:
        """Another operation is in progress."""
        restart_node(self.lab, self.spine, self.user)
        self.assert_blocked("Restart node is in progress: wait for it to end.")

    def test_host_offline(self) -> None:
        """Host offline."""
        self.host.last_seen_at = timezone.now() - timedelta(hours=1)
        self.host.save()
        self.host.refresh_status()
        self.assert_blocked("Host lab-host-1 is offline.")

    def test_host_maintenance(self) -> None:
        """Host in maintenance."""
        self.host.maintenance = True
        self.host.save()
        self.host.refresh_status()
        self.assert_blocked("Host lab-host-1 is maintenance.")

    def test_validation_errors(self) -> None:
        """The topology has errors."""
        self.spine.image_reference = "unknown.example.net/missing/image:1"
        self.spine.save()
        self.assert_blocked("The topology has 1 error: ")


class ViewTests(test_redeploy.RedeployTestCase):
    """``/labs/<id>/forwards/apply`` and its answers."""

    def setUp(self) -> None:
        """Log the owner in."""
        super().setUp()
        self.client.force_login(self.user)
        self.url = f"/labs/{self.lab.pk}/forwards/apply"

    def test_dialog(self) -> None:
        """Every item, the extraction checked, the button names the lab."""
        response = self.client.get(self.url, **HTMX)
        page = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("Redeploy dc-fabric to apply 1 port forward change?", page)
        for text in (
            "Changes applied",
            "Every node restarts",
            "Open sessions are cut",
            "Running state is lost",
            "No image update",
            'name="extract_configs" checked',
            "Redeploy dc-fabric</button>",
            "ssh lab-host-1.example.com -p 20000",
        ):
            self.assertIn(text, page)
        self.assertNotIn("disabled>", page.split("modal-footer")[1])

    def test_dialog_without_extraction(self) -> None:
        """No router to extract: the dialog does not refer to an extraction it does not show."""
        Template.objects.update(config_extraction=False)
        page = self.client.get(self.url, **HTMX).content.decode()
        self.assertIn("Running state is lost", page)
        self.assertNotIn("extract_configs", page)
        self.assertNotIn("save below", page)

    def test_dialog_blocked(self) -> None:
        """A blocking reason disables the button."""
        self.rule.delete()
        page = self.client.get(self.url, **HTMX).content.decode()
        self.assertIn("Apply now cannot run now", page)
        self.assertIn('type="submit" disabled', page)

    def test_dialog_outside_htmx(self) -> None:
        """Opened directly: the Access tab."""
        response = self.client.get(self.url)
        self.assertRedirects(response, f"/labs/{self.lab.pk}/?tab=access")

    def test_post(self) -> None:
        """The redeploy is queued, the lab page loads on the Access tab it came from."""
        dialog = self.client.get(self.url, **HTMX)
        self.assertContains(dialog, '<input type="hidden" name="next" value="access">')
        response = self.client.post(self.url, {"extract_configs": "on"}, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], f"/labs/{self.lab.pk}/?tab=access")
        operation = Operation.objects.get(kind=Operation.Kind.LAB_REDEPLOY)
        self.assertEqual(operation.jobs.get().type, Job.Type.CONFIG_SAVE)

    def test_post_from_the_map(self) -> None:
        """Opened from the node panel of the map, the redeploy comes back to the map."""
        dialog = self.client.get(self.url, {"next": "map"}, **HTMX)
        self.assertContains(dialog, '<input type="hidden" name="next" value="map">')
        response = self.client.post(self.url, {"next": "map"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], f"/labs/{self.lab.pk}/?tab=map")

    def test_post_unchecked(self) -> None:
        """Extraction unchecked: no ``config.save``."""
        self.client.post(self.url, {}, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.LAB_REDEPLOY)
        self.assertFalse(operation.jobs.filter(type=Job.Type.CONFIG_SAVE).exists())

    def test_post_refused(self) -> None:
        """A refusal comes back in the dialog (422), or as a message outside HTMX."""
        self.rule.delete()
        response = self.client.post(self.url, {}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertIn("has no pending port forward change", response.content.decode())
        response = self.client.post(self.url, {})
        self.assertRedirects(response, f"/labs/{self.lab.pk}/?tab=access")

    def test_read_access(self) -> None:
        """A reader gets 403."""
        reader = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        self.assertEqual(self.client.get(self.url, **HTMX).status_code, 403)
        self.assertEqual(self.client.post(self.url, {}, **HTMX).status_code, 403)
        self.assertEqual(self.client.post(f"{self.url}/continue", **HTMX).status_code, 403)

    def waiting(self) -> Operation:
        """Queue a redeploy whose extraction of leaf1 failed."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), save_result(leaf1=None, spine1="x\n"))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.WAITING_USER)
        return operation

    def test_waiting_panel(self) -> None:
        """The progress panel names the failed node and offers both answers."""
        self.waiting()
        page = self.client.get(f"/labs/{self.lab.pk}/").content.decode()
        self.assertIn("The extraction failed for 1 node: nothing is stopped yet", page)
        self.assertIn("<code>leaf1</code>: container exited", page)
        self.assertIn(f"/labs/{self.lab.pk}/forwards/apply/continue", page)
        self.assertIn(f"/labs/{self.lab.pk}/forwards/apply/cancel", page)
        self.assertIn("Applying the port forward changes", page)

    def test_continue(self) -> None:
        """Go on: the destroy and start jobs exist, the head reloads."""
        operation = self.waiting()
        response = self.client.post(f"{self.url}/continue", **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertIn("lab-action", response["HX-Trigger"])
        self.assertTrue(operation.jobs.filter(type=Job.Type.LAB_DESTROY).exists())

    def test_cancel(self) -> None:
        """Cancel: the lab keeps running."""
        operation = self.waiting()
        response = self.client.post(f"{self.url}/cancel", **HTMX)
        self.assertIn("nothing was stopped", response["HX-Trigger"])
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.CANCELLED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_answer_without_waiting(self) -> None:
        """No redeploy waits: an error toast."""
        response = self.client.post(f"{self.url}/continue", **HTMX)
        self.assertIn("No operation of dc-fabric waits for an answer.", response["HX-Trigger"])

    def test_notice_for_shared_users(self) -> None:
        """A person notified sees who redeploys; the one who asked does not."""
        bob = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=bob, access=LabShare.Access.READ)
        redeploy_lab(self.lab, self.user)
        page = self.client.get(f"/labs/{self.lab.pk}/").content.decode()
        self.assertNotIn('id="redeploy-notice"', page)
        self.client.force_login(bob)
        page = self.client.get(f"/labs/{self.lab.pk}/").content.decode()
        self.assertIn("is redeploying dc-fabric to apply port forward changes", page)

    def test_buttons(self) -> None:
        """Access tab, map node panel and studio offer Apply now."""
        access = self.client.get(f"/labs/{self.lab.pk}/?tab=access").content.decode()
        self.assertIn(f'hx-get="{self.url}"', access)
        panel = self.client.get(
            f"/labs/{self.lab.pk}/map/panel?device=node-{self.spine.pk}", **HTMX
        ).content.decode()
        self.assertIn(f'hx-get="{self.url}?next=map"', panel)
        studio = self.client.get(f"/labs/{self.lab.pk}/studio").content.decode()
        self.assertIn(f'hx-get="{self.url}"', studio)
