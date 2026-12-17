"""Lab page: lifecycle actions, live progress panel and Activity tab."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.models import Template
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, Node, PortForward
from apps.labs.tests.helpers import HTMX, make_user
from apps.operations.models import Job, Operation
from apps.operations.tests.test_labs import LabTestCase, nodes_result, run_job

TAB = {**HTMX, "HTTP_HX_TARGET": "tab-content"}


def triggers(response, header: str = "HX-Trigger") -> dict:
    """Return the events of the ``HX-Trigger`` header (or ``header``) of ``response``."""
    return json.loads(response.get(header, "{}") or "{}")


class LifecycleFixture(LabTestCase):
    """A startable two-router lab of alice; bob reads it; an administrator."""

    def setUp(self) -> None:
        """Sign alice in."""
        super().setUp()
        self.bob = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=self.bob, access=LabShare.Access.READ)
        self.admin = make_user("admin", Role.ADMINISTRATOR)
        self.client.force_login(self.user)

    def url(self, name: str, *args) -> str:
        """Return the URL ``labs:<name>`` of the lab."""
        return reverse(f"labs:{name}", args=[self.lab.pk, *args])

    def answer(self, operation: Operation, **states: str) -> None:
        """Answer every job of ``operation`` with success."""
        for job in operation.jobs.order_by("sequence"):
            result = nodes_result(self.lab, **states) if job.type.startswith("lab.") else {}
            if job.type == Job.Type.IMAGES_ENSURE:
                result = {"images": []}
            if job.type == Job.Type.LAB_DESTROY:
                result = {"ok": True, "leftovers": []}
            run_job(job, result)
        self.lab.refresh_from_db()


class ActionTests(LifecycleFixture):
    """POST lifecycle actions of the lab page and their dialogs."""

    def test_start_dialog(self) -> None:
        """The dialog lists the nodes and what they boot with; opened directly, the lab page."""
        response = self.client.get(self.url("start"), **HTMX)
        self.assertContains(response, 'id="m-start"')
        self.assertContains(response, "leaf1")
        self.assertContains(response, "spine1")
        self.assertRedirects(self.client.get(self.url("start")), self.url("detail"))

    def test_start_dialog_host_offline(self) -> None:
        """Host offline: the dialog says so up front, Start disabled, no registry check."""
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with patch("apps.labs.views.start.start_updates") as updates:
            response = self.client.get(self.url("start"), **HTMX)
        updates.assert_not_called()
        self.assertContains(response, 'id="start-blocker"')
        self.assertContains(response, "Host lab-host-1 is offline")
        self.assertContains(response, 'type="submit" disabled>')

    def test_start_dialog_host_without_kvm(self) -> None:
        """A VM-based node on a host without /dev/kvm, on an LXC host: warnings, Start kept."""
        node = self.lab.nodes.order_by("name").first()
        Template.objects.filter(pk=node.template_id).update(kind=Template.Kind.FORTINET_FORTIGATE)
        response = self.client.get(self.url("start"), **HTMX)
        self.assertNotContains(response, 'id="start-no-kvm"')
        self.host.facts = {**self.host.facts, "virtualization": "lxc", "kvm": False}
        self.host.save(update_fields=["facts"])
        response = self.client.get(self.url("start"), **HTMX)
        self.assertContains(response, 'id="start-no-kvm"')
        self.assertContains(response, node.name)
        self.assertContains(response, "lab-host-1 is a container (lxc)")
        self.assertNotContains(response, 'type="submit" disabled>')

    def test_start_dialog_routeros_without_kvm(self) -> None:
        """RouterOS boots a VM: a host without /dev/kvm gets the warning naming the node."""
        node = self.lab.nodes.order_by("name").first()
        Template.objects.filter(pk=node.template_id).update(kind=Template.Kind.MIKROTIK_ROS)
        self.host.facts = {**self.host.facts, "kvm": False}
        self.host.save(update_fields=["facts"])
        response = self.client.get(self.url("start"), **HTMX)
        self.assertContains(response, 'id="start-no-kvm"')
        self.assertContains(response, node.name)

    def test_start_dialog_ocnos_without_kvm(self) -> None:
        """OcNOS boots a VM: a host without /dev/kvm gets the warning naming the node."""
        node = self.lab.nodes.order_by("name").first()
        Template.objects.filter(pk=node.template_id).update(kind=Template.Kind.IPINFUSION_OCNOS)
        response = self.client.get(self.url("start"), **HTMX)
        self.assertNotContains(response, 'id="start-no-kvm"')
        self.host.facts = {**self.host.facts, "kvm": False}
        self.host.save(update_fields=["facts"])
        page = self.client.get(self.url("start"), **HTMX).content.decode()
        self.assertIn('id="start-no-kvm"', page)
        callout = page.split('id="start-no-kvm"')[1].split("</div></div>")[0]
        self.assertIn(node.name, callout)

    def test_start_dialog_generic_vm_without_kvm(self) -> None:
        """A generic VM boots a VM: a host without /dev/kvm gets the warning naming the node,
        as for the other VM-based kinds; a host with it gets none."""
        node = self.lab.nodes.order_by("name").first()
        Template.objects.filter(pk=node.template_id).update(kind=Template.Kind.GENERIC_VM)
        response = self.client.get(self.url("start"), **HTMX)
        self.assertNotContains(response, 'id="start-no-kvm"')
        self.host.facts = {**self.host.facts, "kvm": False}
        self.host.save(update_fields=["facts"])
        page = self.client.get(self.url("start"), **HTMX).content.decode()
        self.assertIn('id="start-no-kvm"', page)
        callout = page.split('id="start-no-kvm"')[1].split("</div></div>")[0]
        self.assertIn(node.name, callout)

    def test_start_dialog_inotify_short_for_xrd(self) -> None:
        """Two XRd on a host allowing 128 inotify instances: a warning naming the fix."""
        Template.objects.filter(pk__in=self.lab.nodes.values("template")).update(
            kind=Template.Kind.CISCO_XRD
        )
        response = self.client.get(self.url("start"), **HTMX)
        self.assertNotContains(response, 'id="start-inotify"')  # limits not reported
        self.host.facts = {
            **self.host.facts,
            "inotify_max_user_instances": 128,
            "inotify_max_user_watches": 489593,
        }
        self.host.save(update_fields=["facts"])
        response = self.client.get(self.url("start"), **HTMX)
        self.assertContains(response, 'id="start-inotify"')
        self.assertContains(response, "2 Cisco XRd may not start on lab-host-1")
        self.assertContains(response, "allows 128 instances and 489593 watches")
        self.assertContains(response, "fs.inotify.max_user_instances = 64000")
        self.assertNotContains(response, 'type="submit" disabled>')
        self.host.facts = {**self.host.facts, "inotify_max_user_instances": 64000}
        self.host.save(update_fields=["facts"])
        self.assertNotContains(self.client.get(self.url("start"), **HTMX), 'id="start-inotify"')

    def test_start(self) -> None:
        """The start is queued; the lab page reloads on its progress panel."""
        response = self.client.post(self.url("start"), **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], self.url("detail"))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DEPLOYING)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "?watch=")

    def test_start_full_page(self) -> None:
        """Without HTMX: a message and the lab page."""
        response = self.client.post(self.url("start"))
        self.assertRedirects(response, self.url("detail"))
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Start requested for dc-fabric"])

    def test_refused_is_an_error_toast(self) -> None:
        """A refused action is an error toast; a refused start comes back in its dialog."""
        self.client.post(self.url("start"), **HTMX)
        response = self.client.post(self.url("start"), **HTMX)
        self.assertContains(response, "cannot start", status_code=422)
        response = self.client.post(self.url("resume"), **HTMX)
        notify = triggers(response)["notify"]
        self.assertEqual(notify["status"], "error")

    def test_read_only_gets_403(self) -> None:
        """Bob reads the lab: every action and dialog is a 403; a stranger gets a 404."""
        self.client.force_login(self.bob)
        for name in ("start", "stop", "pause", "resume", "force-stop", "restart-node"):
            self.assertEqual(self.client.post(self.url(name), **HTMX).status_code, 403, name)
        self.assertEqual(self.client.get(self.url("start"), **HTMX).status_code, 403)
        self.client.force_login(make_user("stranger"))
        self.assertEqual(self.client.post(self.url("start"), **HTMX).status_code, 404)

    def test_stop_dialog_and_destroy(self) -> None:
        """Running: Pause or Destroy, extraction offered; Destroy is the default."""
        self.answer(self.start())
        response = self.client.get(self.url("stop"), **HTMX)
        self.assertContains(response, 'id="m-stop"')
        self.assertContains(response, 'value="destroy" checked')
        # The submit button names the chosen action: Pause or Stop.
        self.assertContains(response, "put 'Pause' into #stop-submit-label")
        self.assertContains(response, '<span id="stop-submit-label">Stop</span>')
        response = self.client.post(self.url("stop"), {"mode": "destroy"}, **HTMX)
        self.assertIn("Stop requested", triggers(response)["notify"]["message"])
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_STOP)
        self.assertEqual(operation.options, {"extract_configs": False})

    def test_stop_dialog_extraction_wording(self) -> None:
        """One extractable node reads "1 router or firewall", more read in the plural."""
        for count, text in ((1, "(1 router or firewall)"), (2, "(2 routers and firewalls)")):
            with self.subTest(count=count):
                html = render_to_string(
                    "lab/stop_modal.html", {"lab": self.lab, "extractable": count, "node_count": 2}
                )
                self.assertIn(text, html)

    def test_stop_with_pause(self) -> None:
        """The Pause choice pauses; then the paused lab offers Stop only."""
        self.answer(self.start())
        response = self.client.post(self.url("stop"), {"mode": "pause"}, **HTMX)
        self.assertIn("Pause requested", triggers(response)["notify"]["message"])
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_PAUSE)
        self.answer(operation)
        self.assertEqual(self.lab.state, Lab.State.PAUSED)
        response = self.client.get(self.url("stop"), **HTMX)
        self.assertContains(response, 'id="m-stop-paused"')
        self.client.post(self.url("resume"), **HTMX)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RESUMING)

    def test_pause_endpoint(self) -> None:
        """``/pause`` pauses a running lab."""
        self.answer(self.start())
        self.client.post(self.url("pause"), **HTMX)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.PAUSING)

    def test_force_stop(self) -> None:
        """A failed lab is force stopped: stopped at once, cleanup queued."""
        operation = self.start()
        run_job(operation.jobs.get(type=Job.Type.IMAGES_ENSURE), {"images": []})
        run_job(operation.jobs.get(type=Job.Type.LAB_DEPLOY), error="boom")
        self.assertContains(self.client.get(self.url("force-stop"), **HTMX), 'id="m-force"')
        response = self.client.post(self.url("force-stop"), **HTMX)
        self.assertIn("cleanup scheduled", triggers(response)["notify"]["message"])
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.assertTrue(self.lab.cleanup_pending)

    def test_restart_node(self) -> None:
        """The dialog lists the nodes; the chosen one restarts; an unknown one is a 422."""
        self.answer(self.start())
        response = self.client.get(self.url("restart-node"), **HTMX)
        self.assertContains(response, "leaf1")
        response = self.client.post(self.url("restart-node"), {"node": "999999"}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Choose a node of the lab.", status_code=422)
        leaf1 = self.lab.nodes.get(name="leaf1")
        response = self.client.post(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertIn("Restart requested for leaf1", triggers(response)["notify"]["message"])
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.NODE_RESTART)
        self.assertEqual(operation.options, {"node": "leaf1"})

    def test_restart_dialog_of_an_exited_node(self) -> None:
        """An exited node: the dialog says its links are recreated."""
        self.answer(self.start())
        leaf1 = self.lab.nodes.get(name="leaf1")
        response = self.client.get(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertNotContains(response, 'id="restart-exited"')
        leaf1.runtime_state = leaf1.RuntimeState.EXITED
        leaf1.save(update_fields=["runtime_state"])
        response = self.client.get(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertContains(response, 'id="restart-exited"')
        self.assertContains(response, "leaf1 had stopped: its links are recreated as it starts")
        Host.objects.filter(pk=self.lab.host_id).update(status=Host.Status.OFFLINE)
        response = self.client.get(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertNotContains(response, 'id="restart-exited"')

    def test_restart_dialog_offers_the_peers(self) -> None:
        """An exited node: its running peers can restart too, cEOS checked."""
        self.answer(self.start())
        leaf1, leaf2 = self.lab.nodes.get(name="leaf1"), self.lab.nodes.get(name="spine1")
        Node.objects.filter(pk=leaf1.pk).update(runtime_state=Node.RuntimeState.EXITED)
        box = f'name="restart_peers" value="{leaf2.pk}" id="restart-peer-{leaf2.pk}"'
        Template.objects.filter(pk=leaf2.template_id).update(kind=Template.Kind.LINUX)
        response = self.client.get(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertContains(response, 'id="restart-peers"')
        self.assertContains(response, box + ">")
        Template.objects.filter(pk=leaf2.template_id).update(kind=Template.Kind.ARISTA_CEOS)
        response = self.client.get(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertContains(response, box + " checked>")
        # A running node: its links are kept, no peer to restart.
        response = self.client.get(self.url("restart-node"), {"node": leaf2.pk}, **HTMX)
        self.assertNotContains(response, 'id="restart-peers"')

        self.client.post(
            self.url("restart-node"), {"node": leaf1.pk, "restart_peers": [leaf2.pk]}, **HTMX
        )
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.NODE_RESTART)
        job = operation.jobs.get(type=Job.Type.NODE_RESTART)
        self.assertEqual(job.payload["restart_peers"], ["spine1"])
        self.assertIn("Also restarts spine1 if its link to leaf1 is recreated.", operation.log)

    def test_refresh_state_of_a_draft(self) -> None:
        """A draft lab has nothing on the host: the item is disabled, a POST is refused."""
        page = self.client.get(self.url("detail"))
        self.assertNotContains(page, 'data-action="refresh"')
        self.assertContains(page, "nothing of it is on the host")
        notify = triggers(self.client.post(self.url("refresh"), **HTMX))["notify"]
        self.assertEqual(notify["status"], "error")
        self.assertIn("was never started", notify["message"])
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_REFRESH).exists())
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.HOST_CHECK).exists())

    def test_refresh_state(self) -> None:
        """Refresh state asks the daemon of the host for a report; write access."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        response = self.client.post(self.url("refresh"), **HTMX)
        notify = triggers(response)["notify"]
        self.assertEqual(
            notify["message"],
            "State refresh requested for dc-fabric: the page shows any change within a few seconds",
        )
        # A lab-side operation, not a host check.
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.HOST_CHECK).exists())
        operation = Operation.objects.get(kind=Operation.Kind.LAB_REFRESH)
        self.assertEqual(
            (operation.lab, operation.host, operation.user),
            (self.lab, self.lab.host, self.user),
        )
        self.assertEqual(list(operation.jobs.values_list("type", flat=True)), [Job.Type.HOST_FACTS])
        self.assertIn("Refresh state of dc-fabric asked by alice.", operation.log)
        # A second click while the first one waits reuses it.
        self.client.post(self.url("refresh"), **HTMX)
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.LAB_REFRESH).count(), 1)
        self.assertContains(self.client.get(self.url("detail")), 'data-action="refresh"')
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(self.url("refresh"), **HTMX).status_code, 403)

    def test_refresh_state_blocks_nothing(self) -> None:
        """A refresh in progress leaves the lab free, and a busy lab can still be refreshed."""
        self.answer(self.start())
        self.client.post(self.url("refresh"), **HTMX)
        refresh = Operation.objects.get(kind=Operation.Kind.LAB_REFRESH)
        self.assertTrue(refresh.is_active)
        page = self.client.get(self.url("detail"))
        self.assertNotContains(page, 'id="op-panel"')
        self.assertContains(page, 'data-action="stop"')
        # Another lab operation starts beside it (no LabBusy, no unique index error).
        leaf1 = self.lab.nodes.get(name="leaf1")
        response = self.client.post(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "success")
        restart = Operation.objects.get(kind=Operation.Kind.NODE_RESTART)
        self.assertTrue(restart.is_active)
        # And a refresh is accepted while that operation runs.
        run_job(refresh.jobs.get(), {"daemon_version": "1.0.0"})
        refresh.refresh_from_db()
        self.assertEqual(refresh.status, Operation.Status.SUCCEEDED)
        response = self.client.post(self.url("refresh"), **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "success")
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.LAB_REFRESH).count(), 2)
        self.assertEqual(
            Operation.objects.filter(lab=self.lab, status__in=Operation.ACTIVE_STATUSES).count(), 2
        )

    def test_refresh_state_offline_host(self) -> None:
        """An offline host: the operation waits in the host queue and the toast says so."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        Host.objects.filter(pk=self.lab.host_id).update(status=Host.Status.OFFLINE)
        notify = triggers(self.client.post(self.url("refresh"), **HTMX))["notify"]
        self.assertIn("is offline: dc-fabric is refreshed when its daemon", notify["message"])
        refresh = Operation.objects.get(kind=Operation.Kind.LAB_REFRESH)
        self.assertEqual(refresh.status, Operation.Status.QUEUED)

    def test_export(self) -> None:
        """Export is a zip named after the lab, for read access too."""
        self.assertContains(self.client.get(self.url("detail")), 'data-action="export"')
        self.client.force_login(self.bob)
        response = self.client.get(self.url("export"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="dc-fabric.zip"')


class HeadTests(LifecycleFixture):
    """The head of the lab page: buttons per state and the progress panel."""

    def test_buttons_per_state(self) -> None:
        """Draft: Start. Deploying: Stop. Running: Stop and More. Read-only: none."""
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="start"')
        self.assertNotContains(page, 'id="op-panel"')
        self.client.post(self.url("start"), **HTMX)
        page = self.client.get(self.url("detail"))
        self.assertNotContains(page, 'data-action="start"')
        self.assertContains(page, 'data-action="stop"')
        self.assertContains(page, 'id="op-panel"')
        self.answer(Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_START))
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="stop"')
        self.assertContains(page, 'data-action="restart-node"')
        self.client.force_login(self.bob)
        page = self.client.get(self.url("detail"))
        for action in ("stop", "restart-node", "refresh", "delete"):
            self.assertNotContains(page, f'data-action="{action}"')
        # Export stays; Duplicate is shown disabled: it needs write access (the licenses).
        self.assertContains(page, "Duplicate (write access needed)")
        self.assertNotContains(page, self.url("duplicate"))
        self.assertContains(page, 'data-action="export"')
        viewer = make_user("viewer", Role.VIEWER)
        LabShare.objects.create(lab=self.lab, user=viewer, access=LabShare.Access.READ)
        self.client.force_login(viewer)
        page = self.client.get(self.url("detail"))
        self.assertNotContains(page, 'data-action="duplicate"')
        self.assertContains(page, 'data-action="export"')

    def test_access_tab_while_an_operation_runs(self) -> None:
        """Apply now and Discard all wait for the operation; counters follow the head."""
        self.answer(self.start())
        leaf1 = self.lab.nodes.get(name="leaf1")
        for port, status in (
            (22, PortForward.Status.DEPLOYED),
            (830, PortForward.Status.PENDING_REMOVE),
        ):
            PortForward.objects.create(
                lab=self.lab, node=leaf1, node_port=port, host_port=20000 + port, status=status
            )
        tab = self.client.get(self.url("detail"), {"tab": "access"}, **TAB)
        self.assertContains(tab, 'hx-get="{}"'.format(self.url("apply")))
        self.client.post(self.url("pause"), **HTMX)
        tab = self.client.get(self.url("detail"), {"tab": "access"}, **TAB)
        self.assertNotContains(tab, 'hx-get="{}"'.format(self.url("apply")))
        self.assertNotContains(tab, 'hx-post="{}"'.format(self.url("forward-discard-all")))
        self.assertContains(tab, 'data-action="apply"')
        live = self.client.get(self.url("live"), **HTMX)
        count = self.lab.port_forwards.count()
        self.assertContains(live, f'id="lab-cnt-access" hx-swap-oob="true">{count}<')
        self.answer(Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_PAUSE))
        self.client.post(self.url("stop"), {"mode": "destroy"}, **HTMX)
        self.answer(Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_STOP))
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        live = self.client.get(self.url("live"), **HTMX)
        self.assertContains(live, f'id="lab-cnt-access" hx-swap-oob="true">{count - 1}<')

    def test_progress_panel_steps_and_log(self) -> None:
        """While the start runs: title, steps, log and polling of the head."""
        operation = self.start()
        run_job(operation.jobs.get(type=Job.Type.IMAGES_ENSURE), {"images": []})
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "Starting the lab")
        self.assertContains(page, 'data-step-state="done"', count=2)
        self.assertContains(page, 'data-step-state="current"', count=1)
        self.assertContains(page, "Deploy")
        self.assertContains(page, "asked by alice")
        self.assertContains(page, f"?watch={operation.pk}")
        self.assertContains(
            page,
            'hx-trigger="every 2s, lab-action from:body, lab-access from:body, lab-git from:body"',
        )
        # No operation status badge while it runs: "Running" would read as the lab state.
        self.assertNotContains(page, '<span class="badge--blue">Running</span>')

    def test_failed_lab_shows_the_failed_operation(self) -> None:
        """A failed lab keeps the panel of the failed start, with its error; Force stop, Retry."""
        operation = self.start()
        run_job(operation.jobs.get(type=Job.Type.IMAGES_ENSURE), {"images": []})
        run_job(operation.jobs.get(type=Job.Type.LAB_DEPLOY), error="host port already in use")
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "Start lab failed")
        self.assertContains(page, "host port already in use")
        self.assertContains(page, 'data-step-state="failed"')
        self.assertContains(page, 'data-action="force-stop"')
        self.assertContains(page, 'data-action="retry"')
        self.assertNotContains(page, "every 2s")

    def test_failed_stop_offers_retry_stop(self) -> None:
        """A lab failed by its stop: Retry stop, not Retry start."""
        self.answer(self.start())
        self.client.post(self.url("stop"), {"mode": "destroy"}, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.LAB_STOP)
        run_job(operation.jobs.get(), error="lab not found on the host")
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="retry-stop"')
        self.assertContains(page, "Retry the stop")
        self.assertNotContains(page, 'data-action="retry"')

    def test_failed_extraction_asks_to_stop_anyway(self) -> None:
        """Stop with extraction on a daemon that cannot extract: the lab keeps running and the
        panel offers Stop anyway or Cancel."""
        self.answer(self.start())
        self.client.post(self.url("stop"), {"mode": "destroy", "extract_configs": "on"}, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.LAB_STOP)
        run_job(operation.jobs.get(), error='This daemon does not handle "config.save" jobs')
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "the lab is not stopped yet")
        self.assertContains(page, "Stop anyway")
        self.assertNotContains(page, "Retry start")
        response = self.client.post(self.url("apply-cancel"), **HTMX)
        self.assertIn("the lab keeps running", triggers(response)["notify"]["message"])
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.CANCELLED)

    def test_busy_running_lab_offers_force_stop(self) -> None:
        """A running lab with an operation in progress: Stop disabled, Force stop offered (an
        operation that never ends must not lock the lab)."""
        self.answer(self.start())
        page = self.client.get(self.url("detail"))
        self.assertNotContains(page, 'data-action="force-stop"')
        leaf1 = self.lab.nodes.get(name="leaf1")
        self.client.post(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="force-stop"')
        self.assertNotContains(page, 'data-action="stop"')

    def test_disabled_buttons_say_why(self) -> None:
        """Every disabled button of the head says why in its title: Stop and Resume of a busy
        paused lab, Retry while busy, Stop during a transition."""
        wait = 'disabled title="Wait for the operation in progress to end, or force stop">'
        self.answer(self.start())
        self.client.post(self.url("stop"), {"mode": "pause"}, **HTMX)
        self.answer(Operation.objects.get(kind=Operation.Kind.LAB_PAUSE))
        busy = Operation.objects.create(
            kind=Operation.Kind.CONFIG_EXTRACT,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.RUNNING,
        )
        page = self.client.get(self.url("detail")).content.decode()
        self.assertIn(f'{wait}<svg class="ic" aria-hidden="true"><use href="#i-stop"/>', page)
        self.assertIn(f'{wait}<svg class="ic" aria-hidden="true"><use href="#i-play"/>', page)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.FAILED)
        page = self.client.get(self.url("detail")).content.decode()
        self.assertRegex(page, rf"{wait}<svg[^>]*>.*</svg>Retry (stop|start)")
        busy.finish(Operation.Status.SUCCEEDED, "")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPING)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'title="The lab is stopping: wait for it to end')

    def test_automatic_run_leaves_stop_and_the_node_actions_offered(self) -> None:
        """ "Enable management services" after a start: Stop, Restart node and Stop node stay
        offered and cancel it."""
        self.answer(self.start())
        services = Operation.objects.create(
            kind=Operation.Kind.SERVICES_ENABLE,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.RUNNING,
        )
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="stop"')
        self.assertContains(page, 'data-action="restart-node"')
        tab = self.client.get(self.url("detail") + "?tab=nodes", **TAB)
        self.assertContains(tab, 'data-action="restart-node" aria-label="Restart leaf1"')
        self.assertContains(tab, 'data-action="stop-node" aria-label="Stop leaf1"')
        response = self.client.post(self.url("stop"), {"mode": "destroy"}, **HTMX)
        self.assertNotIn("in progress", triggers(response)["notify"]["message"])
        services.refresh_from_db()
        self.assertEqual(services.status, Operation.Status.CANCELLED)
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.LAB_STOP).exists())

    def test_force_stop_cleanup_explained(self) -> None:
        """A stopped lab whose cleanup is queued: Start disabled and the panel says why."""
        self.answer(self.start())
        self.client.post(self.url("force-stop"), **HTMX)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, "Cleaning up after a force stop")
        self.assertContains(page, "Waiting for the daemon of lab-host-1")
        self.assertContains(page, 'title="Wait for the operation in progress to end"')

    def test_live_poll_and_end_notification(self) -> None:
        """``live`` renders the head; once the watched operation ends: toast and ``lab-done``."""
        operation = self.start()
        url = self.url("live")
        response = self.client.get(url, {"watch": operation.pk}, **HTMX)
        self.assertContains(response, 'id="lab-live"')
        self.assertNotIn("notify", triggers(response))
        self.answer(operation)
        response = self.client.get(url, {"watch": operation.pk}, **HTMX)
        self.assertEqual(triggers(response)["notify"]["message"], "dc-fabric: Start lab done")
        self.assertIn("lab-done", triggers(response, "HX-Trigger-After-Settle"))
        self.assertNotContains(response, 'id="op-panel"')
        self.assertRedirects(self.client.get(url), self.url("detail"))

    def test_live_follows_a_start_from_elsewhere(self) -> None:
        """An idle head asks with ``?seen=``: 204 until the lab changes, then the new head."""
        page = self.client.get(self.url("detail")).content.decode()
        seen = f"{self.url('live')}?seen=draft.0"
        self.assertIn(f'hx-get="{seen}" hx-trigger="every 15s, lab-state from:body"', page)
        response = self.client.get(self.url("live"), {"seen": "draft.0"}, **HTMX)
        self.assertEqual(response.status_code, 204)
        operation = self.start()  # Another tab starts the lab.
        response = self.client.get(self.url("live"), {"seen": "draft.0"}, **HTMX)
        self.assertContains(response, 'id="op-panel"')
        self.assertContains(response, f"?watch={operation.pk}")
        self.assertNotContains(response, "?seen=")
        self.answer(operation)
        response = self.client.get(self.url("live"), {"seen": f"deploying.{operation.pk}"}, **HTMX)
        self.assertContains(response, "?seen=running.0")
        self.assertContains(response, 'data-action="stop"')

    def test_up_chip_counts_from_the_deploy(self) -> None:
        """Up counts from the end of the deploy, not the start request; none on an offline host."""
        operation = self.start()
        self.answer(operation)
        now = timezone.now()
        Lab.objects.filter(pk=self.lab.pk).update(last_started_at=now - timedelta(minutes=6))
        operation.jobs.filter(type=Job.Type.LAB_DEPLOY).update(
            finished_at=now - timedelta(minutes=1)
        )
        page = self.client.get(self.url("detail")).content.decode()
        self.assertIn("Up 1\xa0minute</span>", page)
        Host.objects.filter(pk=self.lab.host_id).update(status=Host.Status.OFFLINE)
        page = self.client.get(self.url("detail")).content.decode()
        self.assertIn(">Unknown</span>", page)
        self.assertNotIn("Up 1", page)

    def test_live_failure_notification(self) -> None:
        """A failed operation ends with an error toast carrying its summary."""
        operation = self.start()
        run_job(operation.jobs.get(type=Job.Type.IMAGES_ENSURE), {"images": []})
        run_job(operation.jobs.get(type=Job.Type.LAB_DEPLOY), error="disk full")
        response = self.client.get(self.url("live"), {"watch": operation.pk}, **HTMX)
        notify = triggers(response)["notify"]
        self.assertEqual(notify["status"], "error")
        self.assertEqual(notify["message"], "dc-fabric: Start lab failed: disk full")

    def test_live_read_access(self) -> None:
        """A reader polls the head too; a stranger gets a 404."""
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.url("live"), **HTMX).status_code, 200)
        self.client.force_login(make_user("stranger"))
        self.assertEqual(self.client.get(self.url("live"), **HTMX).status_code, 404)


class ActivityTabTests(LifecycleFixture):
    """The Activity tab: operations of the lab with their logs."""

    def test_tab(self) -> None:
        """Rows newest first with title, user, result and duration; full page and fragment."""
        self.answer(self.start(), leaf1="exited")
        self.client.post(self.url("stop"), {"mode": "destroy"}, **HTMX)
        page = self.client.get(self.url("detail"), {"tab": "activity"})
        self.assertContains(page, 'id="lab-activity"')
        self.assertContains(page, ">Activity</a>")
        fragment = self.client.get(self.url("detail"), {"tab": "activity"}, **TAB)
        self.assertNotContains(fragment, "page-head")
        content = fragment.content.decode()
        self.assertLess(content.index("Stop lab"), content.index("Start lab"))
        self.assertContains(fragment, '<span class="badge--green">Success</span>', html=True)
        self.assertContains(fragment, '<span class="badge--gray">Queued</span>', html=False)
        # The chevron is a button: the keyboard opens the log too.
        self.assertContains(
            fragment, '<button class="ns-chev-btn" type="button" aria-expanded="false"'
        )
        self.assertContains(fragment, 'aria-label="Show the log"')

    def test_refresh_state_row(self) -> None:
        """A Refresh state is a row of the tab, with its user and result."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.client.post(self.url("refresh"), **HTMX)
        fragment = self.client.get(self.url("detail"), {"tab": "activity"}, **TAB)
        self.assertContains(fragment, "<td>Refresh state</td>", html=True)
        refresh = Operation.objects.get(kind=Operation.Kind.LAB_REFRESH)
        run_job(refresh.jobs.get(), {"daemon_version": "1.0.0"})
        fragment = self.client.get(self.url("detail"), {"tab": "activity"}, **TAB)
        self.assertContains(fragment, '<span class="badge--green">Success</span>', html=True)
        detail = self.client.get(self.url("operation", refresh.pk), **HTMX)
        self.assertContains(detail, "Job host.facts")

    def test_failure_said_once(self) -> None:
        """A failed row gives its error under the title, unless the title already says it."""
        Operation.objects.create(
            kind=Operation.Kind.LAB_START,
            lab=self.lab,
            status=Operation.Status.FAILED,
            summary="Image transfer failed: no space left on device",
        )
        Operation.objects.create(
            kind=Operation.Kind.NODE_EXEC,
            lab=self.lab,
            status=Operation.Status.FAILED,
            options={"nodes": ["leaf1", "spine1"]},
            summary="2 of 2 failed: leaf1, spine1",
        )
        fragment = self.client.get(self.url("detail"), {"tab": "activity"}, **TAB)
        self.assertContains(
            fragment, '<div class="p2-desc">Image transfer failed: no space left on device</div>'
        )
        self.assertContains(fragment, "Run command on leaf1, spine1, 2 of 2 failed: leaf1, spine1")
        self.assertContains(fragment, "2 of 2 failed: leaf1, spine1", count=1)

    def test_empty(self) -> None:
        """No operation yet."""
        Operation.objects.filter(lab=self.lab).delete()  # the topology save of the setup
        fragment = self.client.get(self.url("detail"), {"tab": "activity"}, **TAB)
        self.assertContains(fragment, "No operation yet")

    def test_operation_log(self) -> None:
        """A row expands to its log; another lab's operation is a 404; readers see it."""
        operation = self.start()
        url = self.url("operation", operation.pk)
        self.client.force_login(self.bob)
        response = self.client.get(url, **HTMX)
        self.assertContains(response, 'colspan="6"')
        self.assertContains(response, "asked by alice")
        self.assertContains(response, 'hx-trigger="every 2s"')
        self.assertRedirects(self.client.get(url), f"{self.url('detail')}?tab=activity")
        other = Operation.objects.create(kind=Operation.Kind.HOST_CHECK, host=self.host)
        self.assertEqual(self.client.get(self.url("operation", other.pk), **HTMX).status_code, 404)
