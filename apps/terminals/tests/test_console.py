"""The Console of a node: the serial console of a
VM-based kind, the CLI of a native kind in its container, one serial session per node."""

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.labs.models import LabShare, Node
from apps.labs.tests.helpers import make_node, make_user
from apps.operations.services.activity import operation_title
from apps.operations.services.deploy_files import SEALED_PASSWORD, daemon_payload
from apps.terminals.models import TerminalSession
from apps.terminals.services.relay import OutputItem, daemon_output
from apps.terminals.services.sessions import (
    TerminalRefused,
    console_method,
    end_session,
    method_of,
    node_blocker,
    node_login,
    open_session,
    request_close,
)
from apps.terminals.tests.helpers import HTMX, TerminalTestCase


class ConsoleTestCase(TerminalTestCase):
    """The lab of ``TerminalTestCase`` with a N9Kv ``r5`` (serial console) and a cEOS ``r2``."""

    def setUp(self) -> None:
        """Add the VM-based node and the cEOS node."""
        super().setUp()
        self.n9kv = make_template(
            "Cisco N9Kv",
            kind=Template.Kind.CISCO_N9KV,
            vendor="Cisco",
            default_image="vrnetlab/cisco_n9kv:10.5.2",
        )
        self.ceos = make_template(
            "Arista cEOS",
            kind=Template.Kind.ARISTA_CEOS,
            vendor="Arista",
            default_image="ceos:4.35.3F",
            credentials_hint="admin / admin",
        )
        running = {"runtime_state": Node.RuntimeState.RUNNING}
        self.r5 = make_node(self.lab, self.n9kv, "r5", container_id="c-r5", **running)
        self.r2 = make_node(self.lab, self.ceos, "r2", container_id="c-r2", **running)


class ConsoleOpenTests(ConsoleTestCase):
    """What a Console runs and queues for the daemon."""

    def test_method_of_each_kind(self) -> None:
        """Serial console for vrnetlab kinds, the CLI for native ones, none for apps."""
        self.assertEqual(console_method(self.r5), TerminalSession.Method.CONSOLE)
        self.assertEqual(console_method(self.r2), TerminalSession.Method.CLI)
        self.assertEqual(console_method(self.r1), TerminalSession.Method.CLI)
        self.assertEqual(console_method(self.app1), "")
        self.assertIn("has no console", node_blocker(self.lab, self.app1, console=True))

    def test_routeros_has_the_serial_console(self) -> None:
        """RouterOS boots a VM (vrnetlab): its Console is the serial console of the VM."""
        routeros = make_template(
            "MikroTik RouterOS",
            kind=Template.Kind.MIKROTIK_ROS,
            vendor="MikroTik",
            default_image="vrnetlab/mikrotik_routeros:7.16.2",
            if_pattern="eth{n}",
        )
        ros1 = make_node(self.lab, routeros, "ros1", container_id="c-ros1")
        self.assertEqual(console_method(ros1), TerminalSession.Method.CONSOLE)

    def test_ocnos_has_the_serial_console(self) -> None:
        """OcNOS boots a VM (vrnetlab) and has no console command: its Console is the serial
        console of the VM."""
        ocnos = make_template(
            "IP Infusion OcNOS",
            kind=Template.Kind.IPINFUSION_OCNOS,
            vendor="IP Infusion",
            default_image="vrnetlab/ipinfusion_ocnos:7.0.0-262",
            if_pattern="eth{n}",
        )
        oc1 = make_node(self.lab, ocnos, "oc1", container_id="c-oc1")
        self.assertEqual(console_method(oc1), TerminalSession.Method.CONSOLE)
        self.assertNotIn("has no console", node_blocker(self.lab, oc1, console=True))

    def test_generic_vm_has_the_serial_console_and_ssh(self) -> None:
        """A generic VM boots a VM (vrnetlab): its Console is the serial console of the VM, its
        Terminal SSH to the guest with the login of the hint."""
        ubuntu = make_template(
            "Our Ubuntu VM",
            kind=Template.Kind.GENERIC_VM,
            vendor="Canonical",
            default_image="vrnetlab/canonical_ubuntu:jammy",
            if_pattern="eth{n}",
            credentials_hint="clab / clab@123",
        )
        vm1 = make_node(self.lab, ubuntu, "vm1", container_id="c-vm1")
        self.assertEqual(console_method(vm1), TerminalSession.Method.CONSOLE)
        self.assertNotIn("has no console", node_blocker(self.lab, vm1, console=True))
        self.assertEqual(method_of(vm1), TerminalSession.Method.SSH)
        self.assertEqual(node_login(vm1), ("clab", "clab@123"))

    def test_serial_console_needs_no_login(self) -> None:
        """No login is known for r5: no Terminal, but its Console opens (the user signs in)."""
        self.assertIn("No login is known", node_blocker(self.lab, self.r5))
        self.assertEqual(node_blocker(self.lab, self.r5, console=True), "")
        session = open_session(self.lab, self.r5, self.user, console=True)
        job = self.terminal_job(session)
        self.assertNotIn(SEALED_PASSWORD, job.payload)
        payload = daemon_payload(job.payload)
        self.assertEqual(
            {k: payload[k] for k in ("method", "container", "container_id", "username", "port")},
            {
                "method": "console",
                "container": "clab-dc-r5",
                "container_id": "c-r5",
                "username": "",
                "port": 0,
            },
        )
        self.assertNotIn("command", payload)
        self.assertEqual(session.target, "serial console of clab-dc-r5")
        self.assertTrue(session.is_console)
        self.assertEqual(operation_title(session.operation), "Console on r5")
        session.operation.refresh_from_db()
        self.assertIn(
            "Console opened by alice on r5 (serial console of clab-dc-r5)", session.operation.log
        )

    def test_cli_of_a_native_kind(self) -> None:
        """cEOS: docker exec of Cli; a template command overrides the default of the kind."""
        session = open_session(self.lab, self.r2, self.user, console=True)
        payload = daemon_payload(self.terminal_job(session).payload)
        self.assertEqual((payload["method"], payload["command"]), ("cli", ["Cli", "-p", "15"]))
        self.assertEqual(session.target, "Cli -p 15 in container clab-dc-r2")
        request_close(session, "closed by the user")
        Template.objects.filter(pk=self.ceos.pk).update(console_command="Cli -p 1")
        self.r2.refresh_from_db()
        session = open_session(self.lab, self.r2, self.user, console=True)
        self.assertEqual(
            daemon_payload(self.terminal_job(session).payload)["command"], ["Cli", "-p", "1"]
        )

    def test_one_serial_session_per_node(self) -> None:
        """A second Console of r5 is refused with who holds it; the CLI has no such rule."""
        first = open_session(self.lab, self.r5, self.user, console=True)
        with self.assertRaisesMessage(TerminalRefused, "You already have the console of r5 open"):
            open_session(self.lab, self.r5, self.user, console=True)
        self.user.first_name, self.user.last_name = "Alice", "Durand"
        self.user.save()
        bob = make_user("bob")
        with self.assertRaisesMessage(TerminalRefused, "The console of r5 is used by Alice Durand"):
            open_session(self.lab, self.r5, bob, console=True)
        # A console closing (the daemon lets the connection go) still holds the port; ended,
        # it frees it.
        first.status = TerminalSession.Status.OPEN
        first.save(update_fields=["status"])
        request_close(first, "closed by the user")
        with self.assertRaisesMessage(TerminalRefused, "The console of r5 is closing: try again"):
            open_session(self.lab, self.r5, bob, console=True)
        end_session(first, "closed by the user")
        open_session(self.lab, self.r5, bob, console=True)
        open_session(self.lab, self.r2, self.user, console=True)
        open_session(self.lab, self.r2, self.user, console=True)

    def test_console_of_a_node_that_is_not_running(self) -> None:
        """The same rules as the Terminal for the lab, the host and the node."""
        Node.objects.filter(pk=self.r5.pk).update(runtime_state=Node.RuntimeState.EXITED)
        self.r5.refresh_from_db()
        self.assertEqual(node_blocker(self.lab, self.r5, console=True), "r5 is not running.")


class ConsoleIdleTests(ConsoleTestCase):
    """A Console that only shows a boot is not idle."""

    def test_output_of_a_console_counts_as_activity(self) -> None:
        """The idle timeout counts the output of a Console, not of a Terminal."""
        console = open_session(self.lab, self.r5, self.user, console=True)
        terminal = open_session(self.lab, self.r1, self.user)
        old = timezone.now() - timedelta(minutes=20)
        TerminalSession.objects.update(last_input_at=old)
        daemon_output(
            self.host,
            [OutputItem(id=s.pk, seq=1, data=b"INIT: booting\r\n") for s in (console, terminal)],
        )
        console.refresh_from_db()
        terminal.refresh_from_db()
        self.assertGreater(console.last_input_at, old)
        self.assertEqual(terminal.last_input_at, old)


class ConsoleViewTests(ConsoleTestCase):
    """The Console button, its URL and its dialog."""

    def test_open_answers_the_console_dialog(self) -> None:
        """POST .../console opens it; the dialog says Console and reconnects to the console."""
        url = reverse("terminals:console", args=[self.lab.pk, self.r5.pk])
        response = self.client.post(url, {"cols": 100, "rows": 30}, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Console of r5")
        self.assertContains(response, "serial console: sign in on it")
        session = TerminalSession.objects.get(node=self.r5)
        self.assertEqual(session.method, TerminalSession.Method.CONSOLE)
        page = self.client.get(reverse("terminals:page", args=[session.token]))
        self.assertContains(page, "Console of r5")
        # The second one is a toast with the holder.
        response = self.client.post(url, **HTMX)
        self.assertEqual(response["HX-Reswap"], "none")
        self.assertIn("You already have the console of r5 open", response["HX-Trigger"])
        # Reconnect, in the box of the ended session, opens the console again.
        TerminalSession.objects.filter(pk=session.pk).update(status="ended")
        ended = self.client.get(reverse("terminals:ended", args=[session.token]), **HTMX)
        self.assertContains(ended, f'hx-post="{url}"')

    def test_read_only_users_get_no_console(self) -> None:
        """Write access only, as the Terminal."""
        carol = make_user("carol")
        LabShare.objects.create(lab=self.lab, user=carol, access=LabShare.Access.READ)
        self.client.force_login(carol)
        url = reverse("terminals:console", args=[self.lab.pk, self.r5.pk])
        self.assertEqual(self.client.post(url, **HTMX).status_code, 403)

    def test_buttons_on_the_nodes_tab_and_the_map(self) -> None:
        """A Console button for r5 and r2, none for the app; off with the reason."""
        nodes = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(nodes, 'aria-label="Console of r5"')
        self.assertContains(nodes, 'aria-label="Console of r2"')
        self.assertNotContains(nodes, 'aria-label="Console of app1"')
        self.assertContains(nodes, 'data-tip="Console (serial)"')
        url = reverse("labs:map-panel", args=[self.lab.pk])
        panel = self.client.get(url, {"device": f"node-{self.r5.pk}"}, **HTMX)
        self.assertContains(panel, "Console</button>")
        Node.objects.filter(pk=self.r5.pk).update(runtime_state=Node.RuntimeState.EXITED)
        panel = self.client.get(url, {"device": f"node-{self.r5.pk}"}, **HTMX)
        self.assertContains(panel, 'title="r5 is not running."')
