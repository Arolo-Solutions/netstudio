"""Port forward rules: ``change_forwards``, Discard, the Access tab and its dialog.

On a draft or stopped lab a rule is saved as deployed; on a deployed lab adding or
removing a rule is saved at once but not applied (pending), and nothing runs on the host.
"""

from django.test import TestCase

from apps.accounts.roles import Role
from apps.daemonapi.services.inventory import receive_inventory
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, PortForward
from apps.labs.services.clab import render_clab_yaml
from apps.labs.services.forwards import (
    EFFECT_TEXTS,
    ForwardRefused,
    NewForward,
    _summary,
    change_forwards,
    discard_all,
    discard_forward,
    effect_text,
    forward_label,
)
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_node, make_user
from apps.labs.tests.test_views import TAB, deploy, messages_of
from apps.labs.tests.topology_data import make_templates
from apps.operations.models import Job, Operation
from apps.operations.services.activity import operation_title

TCP, UDP = PortForward.Protocol.TCP, PortForward.Protocol.UDP
DEPLOYED = PortForward.Status.DEPLOYED
PENDING_ADD = PortForward.Status.PENDING_ADD
PENDING_REMOVE = PortForward.Status.PENDING_REMOVE


class ForwardFixture(TestCase):
    """A lab with a router, an app on the management network and an app off it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Owner, a writer and a reader; host lab-host-1 with the range 20000-20009."""
        cls.owner = make_user("owner")
        cls.writer = make_user("writer")
        cls.reader = make_user("reader")
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.host = make_host(
            status=Host.Status.ONLINE,
            public_address="lab-host-1.example.com",
            port_range_start=20000,
            port_range_end=20009,
        )
        templates = make_templates()
        templates["srl"].credentials_hint = "admin / NokiaSrl1!"
        templates["srl"].save()
        cls.lab = make_lab(cls.owner, cls.host, "dc-fabric", mgmt_subnet="172.20.3.0/24")
        cls.spine = make_node(cls.lab, templates["srl"], "spine1")
        cls.app = make_node(cls.lab, templates["linux"], "app1")
        cls.offline = make_node(cls.lab, templates["linux"], "app2", mgmt_on=False)
        cls.other = make_lab(cls.owner, cls.host, "fw-policy")
        cls.other_node = make_node(cls.other, templates["srl"], "fw1")
        for user, access in ((cls.writer, "write"), (cls.reader, "read"), (cls.viewer, "write")):
            LabShare.objects.create(lab=cls.lab, user=user, access=access)

    def add(self, node=None, port: int = 22, protocol: str = TCP, **fields) -> PortForward:
        """Add one rule through ``change_forwards`` and return it."""
        new = NewForward(node=node or self.spine, node_port=port, protocol=protocol, **fields)
        return change_forwards(self.lab, adds=[new], user=self.owner).added[0]

    def rule(self, node=None, port: int = 22, protocol: str = TCP, **fields) -> PortForward:
        """Create a stored rule directly."""
        values = {"host_port": 20000, "status": DEPLOYED, **fields}
        return PortForward.objects.create(
            lab=self.lab, node=node or self.spine, node_port=port, protocol=protocol, **values
        )

    def set_state(self, state: str) -> None:
        """Put the lab in ``state`` through the state machine."""
        lab = Lab.objects.get(pk=self.lab.pk)
        deploy(lab, state)
        self.lab.refresh_from_db()


class ChangeForwardsTests(ForwardFixture):
    """``change_forwards`` and Discard."""

    def test_stopped_lab_writes_deployed_rules(self) -> None:
        """On a draft lab the rule is deployed (published at the next start), port allocated."""
        rule = self.add(description="SSH")
        self.assertEqual(
            (rule.status, rule.host_port, rule.host_id), (DEPLOYED, 20000, self.host.pk)
        )
        self.assertEqual(self.add(port=830).host_port, 20001)
        self.assertEqual(self.add(port=161, protocol=UDP).host_port, 20000)

    def test_allocation_skips_ports_used_outside_netstudio(self) -> None:
        """A port the daemon inventory reports in use (20000/tcp) is skipped."""
        receive_inventory(
            self.host,
            {
                "images": [],
                "labs": [],
                "containers": [],
                "volumes": [],
                "ports": [
                    {"port": 20000, "protocol": "tcp", "holder": "nginx (pid 99)"},
                    {"port": 20001, "protocol": "sctp", "holder": "ignored"},
                    {"port": "x", "protocol": "tcp"},
                ],
            },
        )
        self.host.refresh_from_db()
        self.assertEqual(
            self.host.bound_ports,
            [{"port": 20000, "protocol": "tcp", "holder": "nginx (pid 99)"}],
        )
        self.assertEqual(self.add().host_port, 20001)
        self.assertEqual(self.add(port=161, protocol=UDP).host_port, 20000)
        # The next inventory replaces the list: the port is free again.
        receive_inventory(
            self.host, {"images": [], "labs": [], "containers": [], "volumes": [], "ports": []}
        )
        self.assertEqual(self.add(port=830).host_port, 20000)

    def test_running_lab_writes_pending_rules_and_no_job(self) -> None:
        """On a running lab the rule is pending_add and no job is created."""
        self.set_state(Lab.State.RUNNING)
        jobs = Job.objects.count()
        rule = self.add()
        self.assertEqual(rule.status, PENDING_ADD)
        self.assertEqual(Job.objects.count(), jobs)
        self.assertEqual(self.lab.pending_forward_changes, 1)

    def test_every_deployed_state_writes_pending(self) -> None:
        """Paused and deploying labs keep the change pending too."""
        states = (Lab.State.PAUSED, Lab.State.DEPLOYING, Lab.State.DEGRADED, Lab.State.FAILED)
        for port, state in enumerate(states, start=1):
            with self.subTest(state=state):
                Lab.objects.filter(pk=self.lab.pk).update(state=state)
                self.lab.refresh_from_db()
                rule = self.add(port=port)
                self.assertEqual(rule.status, PENDING_ADD)

    def test_remove_on_stopped_lab_deletes(self) -> None:
        """On a stopped lab a removed rule is deleted, its port freed."""
        rule = self.rule()
        change = change_forwards(self.lab, removes=[rule], user=self.owner)
        self.assertEqual(change.removed[0].node_port, 22)
        self.assertFalse(PortForward.objects.exists())

    def test_remove_on_running_lab_is_pending(self) -> None:
        """A deployed rule becomes pending_remove and keeps its port; a pending_add is deleted."""
        deployed = self.rule()
        added = self.rule(port=830, host_port=20001, status=PENDING_ADD)
        self.set_state(Lab.State.RUNNING)
        change_forwards(self.lab, removes=[deployed, added], user=self.owner)
        deployed.refresh_from_db()
        self.assertEqual(deployed.status, PENDING_REMOVE)
        self.assertFalse(PortForward.objects.filter(pk=added.pk).exists())
        # The port of the pending removal stays reserved.
        self.assertEqual(self.add(port=443).host_port, 20001)

    def test_pending_rules_in_generated_file(self) -> None:
        """``ports:`` holds deployed and pending_add rules, not pending_remove."""
        self.rule()
        self.rule(port=830, host_port=20001, status=PENDING_ADD)
        self.rule(port=443, host_port=20002, status=PENDING_REMOVE)
        text = render_clab_yaml(self.lab, {})
        self.assertIn("- 20000:22/tcp", text)
        self.assertIn("- 20001:830/tcp", text)
        self.assertNotIn("20002", text)

    def test_manual_host_port(self) -> None:
        """A chosen port is kept; out of range or taken is refused with the lab that uses it."""
        self.assertEqual(self.add(host_port=20005).host_port, 20005)
        PortForward.objects.create(
            lab=self.other, node=self.other_node, node_port=443, host_port=20006
        )
        cases = (
            (20006, "Port 20006/tcp is already used by lab fw-policy on lab-host-1."),
            (20005, "Port 20005/tcp is already used by spine1:22 in this lab."),
            (30000, "Pick a port in the range 20000-20009 of lab-host-1."),
        )
        for port, message in cases:
            with self.subTest(port=port), self.assertRaises(ForwardRefused) as caught:
                self.add(port=830, host_port=port)
            self.assertEqual(
                (str(caught.exception), caught.exception.field), (message, "host_port")
            )
        # Same port number, other protocol: free.
        self.assertEqual(self.add(port=161, protocol=UDP, host_port=20006).host_port, 20006)

    def test_refusals(self) -> None:
        """Off the management network, another lab's node, a duplicate rule, a full range."""
        self.add()
        cases = (
            (NewForward(self.offline, 22), "node", "app2 is not on the management network"),
            (NewForward(self.other_node, 22), "node", "This node belongs to another lab."),
            (NewForward(self.spine, 22), "node_port", "spine1 already forwards 22/tcp"),
        )
        for new, field, message in cases:
            with self.subTest(message=message), self.assertRaises(ForwardRefused) as caught:
                change_forwards(self.lab, adds=[new], user=self.owner)
            self.assertEqual(caught.exception.field, field)
            self.assertIn(message, str(caught.exception))
        for port in range(2, 11):
            self.add(port=port)
        with self.assertRaises(ForwardRefused) as caught:
            self.add(port=99)
        self.assertEqual(caught.exception.field, "host_port")
        self.assertEqual(PortForward.objects.filter(lab=self.lab).count(), 10)

    def test_discard(self) -> None:
        """Discard deletes a pending_add rule and puts a pending_remove one back."""
        added = self.rule(port=830, host_port=20001, status=PENDING_ADD)
        removed = self.rule(status=PENDING_REMOVE)
        self.set_state(Lab.State.RUNNING)
        self.assertEqual(discard_forward(added, self.owner), PENDING_ADD)
        self.assertEqual(discard_forward(removed, self.owner), PENDING_REMOVE)
        removed.refresh_from_db()
        self.assertEqual(removed.status, DEPLOYED)
        self.assertFalse(PortForward.objects.filter(pk=added.pk).exists())
        with self.assertRaises(ForwardRefused):
            discard_forward(removed, self.owner)

    def test_discard_all(self) -> None:
        """Every pending change goes back; deployed rules stay."""
        self.rule()
        self.rule(port=830, host_port=20001, status=PENDING_ADD)
        self.rule(port=443, host_port=20002, status=PENDING_REMOVE)
        self.set_state(Lab.State.RUNNING)
        self.assertEqual(discard_all(self.lab, self.owner), 2)
        self.assertEqual(
            sorted(self.lab.port_forwards.values_list("node_port", "status")),
            [(22, DEPLOYED), (443, DEPLOYED)],
        )
        self.assertEqual(discard_all(self.lab, self.owner), 0)

    def test_activity_and_topology_version(self) -> None:
        """A change is a finished forward_change operation and bumps the topology version."""
        self.set_state(Lab.State.DEPLOYING)
        Operation.objects.create(kind=Operation.Kind.LAB_START, lab=self.lab, host=self.host)
        version = self.lab.topology_version
        self.add(description="SSH")
        self.assertEqual(self.lab.topology_version, version + 1)
        operation = Operation.objects.get(kind=Operation.Kind.FORWARD_CHANGE)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(operation.user, self.owner)
        self.assertEqual(operation.summary, "Port forward added: spine1:22/tcp → 20000 (pending)")
        # The activity row is titled with what changed, not "Change port forwards".
        self.assertEqual(operation_title(operation), operation.summary)

    def test_summary_of_several_changes(self) -> None:
        """Several changes at once are counted per kind in the title."""
        lines = [
            "Port forward added: a",
            "Port forward added: b",
            "Port forward removed: c (pending)",
            "Pending change discarded: d",
        ]
        self.assertEqual(_summary(lines), "Port forwards: 2 added, 1 removed, 1 discarded")
        self.assertEqual(_summary(lines[3:] * 2), "Port forwards: 2 discarded")

    def test_effect_texts(self) -> None:
        """Each state says when a new rule takes effect (``FWD_SUB``)."""
        self.assertIn("first start", effect_text(self.lab))
        for state in (Lab.State.RUNNING, Lab.State.PAUSED, Lab.State.STOPPED):
            Lab.objects.filter(pk=self.lab.pk).update(state=state)
            self.lab.refresh_from_db()
            self.assertEqual(effect_text(self.lab), EFFECT_TEXTS[state])
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPING)
        self.lab.refresh_from_db()
        self.assertIn("The lab is deployed", effect_text(self.lab))


class AccessTabTests(ForwardFixture):
    """The Access tab of the lab page."""

    def url(self, suffix: str = "") -> str:
        """Return a URL of the lab."""
        return f"/labs/{self.lab.pk}/{suffix}"

    def test_tab_lists_rules_with_access(self) -> None:
        """Rules with their access command, the count on the tab; the logins are on Nodes."""
        self.rule(description="SSH")
        self.rule(node=self.app, port=80, host_port=20001)
        self.client.force_login(self.owner)
        response = self.client.get(self.url("?tab=access"))
        self.assertContains(
            response, '>Access <span class="cnt" id="lab-cnt-access">2</span>', html=False
        )
        self.assertContains(response, "ssh admin@lab-host-1.example.com -p 20000")
        self.assertContains(response, "http://lab-host-1.example.com:20001")
        self.assertNotContains(response, "admin / NokiaSrl1!")
        self.assertContains(response, "Add port forward")
        self.assertNotContains(response, "saved but not applied")
        response = self.client.get(self.url("?tab=access"), **TAB)
        self.assertTemplateUsed(response, "lab/partials/tab_access.html")
        self.assertNotContains(response, "<html")
        self.assertContains(self.client.get(self.url("?tab=nodes")), "admin / NokiaSrl1!")
        # A rule without a description is named after its port, muted.
        self.assertContains(response, '<td><span class="ns-muted">HTTP</span></td>', html=False)

    def test_tab_is_named_access(self) -> None:
        """The tab of the access strings reads Access, as its URL (it read Forwarding)."""
        self.client.force_login(self.owner)
        response = self.client.get(self.url())
        self.assertContains(response, ">Access <span", html=False)
        self.assertNotContains(response, "Forwarding")

    def test_pending_rules_on_running_lab(self) -> None:
        """Pending badges, the reserved address, the callout with Discard all, the header chip."""
        self.rule()
        self.rule(port=830, host_port=20001, status=PENDING_ADD)
        self.rule(port=443, host_port=20002, status=PENDING_REMOVE)
        self.set_state(Lab.State.RUNNING)
        self.client.force_login(self.owner)
        response = self.client.get(self.url("?tab=access"))
        self.assertContains(response, "2 changes are saved but not applied")
        self.assertContains(response, "2 port forward changes not applied")
        self.assertContains(response, '<span class="badge--amber">Pending</span>')
        self.assertContains(response, '<span class="badge--rose">Pending removal</span>')
        self.assertContains(response, "Reserved: <code>lab-host-1.example.com:20001</code>")
        self.assertContains(response, "Still works until the redeploy.")
        self.assertContains(response, "Discard all")

    def test_pending_rules_on_deploying_lab(self) -> None:
        """While a start runs, the callout says the changes wait for the next start."""
        self.rule(port=830, host_port=20001, status=PENDING_ADD)
        self.set_state(Lab.State.DEPLOYING)
        self.client.force_login(self.owner)
        response = self.client.get(self.url("?tab=access"))
        self.assertContains(response, "1 change waits for the next start")
        self.assertNotContains(response, "saved but not applied")

    def test_read_only_sees_no_action(self) -> None:
        """Readers and viewers see the rules, no add, remove or discard button."""
        self.rule(status=PENDING_ADD)
        self.set_state(Lab.State.RUNNING)
        for user in (self.reader, self.viewer):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(self.url("?tab=access"))
                self.assertContains(response, "spine1")
                self.assertNotContains(response, "Add port forward")
                self.assertNotContains(response, "Discard")


class ForwardViewTests(ForwardFixture):
    """The add dialog and the remove and discard actions, HTMX and full page."""

    def url(self, suffix: str) -> str:
        """Return a forward URL of the lab."""
        return f"/labs/{self.lab.pk}/forwards/{suffix}"

    def test_dialog(self) -> None:
        """HTMX gets the dialog with the nodes on the network and the state text."""
        self.client.force_login(self.writer)
        response = self.client.get(self.url(f"add?node={self.app.pk}&next=map"), **HTMX)
        self.assertTemplateUsed(response, "lab/forward_modal.html")
        self.assertContains(response, f'<option value="{self.app.pk}" selected>app1</option>')
        self.assertNotContains(response, "app2")
        self.assertContains(response, "BGP 179")
        self.assertContains(response, EFFECT_TEXTS[Lab.State.DRAFT])
        self.assertContains(response, 'name="next" value="map"')
        self.assertIn("HX-Request", response["Vary"])
        response = self.client.get(self.url("add"))
        self.assertRedirects(response, f"/labs/{self.lab.pk}/?tab=access")

    def test_add(self) -> None:
        """A valid rule is saved; HTMX reloads the tab it came from with a toast."""
        self.client.force_login(self.writer)
        data = {"node": self.spine.pk, "protocol": "tcp", "node_port": "22", "description": "SSH"}
        response = self.client.post(self.url("add"), data, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], f"/labs/{self.lab.pk}/?tab=access")
        self.assertEqual(
            messages_of(response),
            ["Port forward saved: spine1:22/tcp → 20000, published at the next start"],
        )
        response = self.client.post(self.url("add"), {**data, "node_port": "830", "next": "map"})
        self.assertRedirects(
            response, f"/labs/{self.lab.pk}/?tab=map", fetch_redirect_response=False
        )
        self.assertEqual(self.lab.port_forwards.count(), 2)

    def test_add_on_running_lab_is_pending(self) -> None:
        """On a running lab the toast says the rule is pending; no job."""
        self.set_state(Lab.State.RUNNING)
        self.client.force_login(self.owner)
        data = {"node": self.spine.pk, "protocol": "tcp", "node_port": "22"}
        response = self.client.post(self.url("add"), data, **HTMX)
        self.assertIn("saved as pending", messages_of(response)[0])
        self.assertEqual(self.lab.port_forwards.get().status, PENDING_ADD)
        self.assertFalse(Job.objects.exists())

    def test_add_errors(self) -> None:
        """Errors come back in the dialog with 422, on the field they concern."""
        self.rule(host_port=20003)
        self.client.force_login(self.owner)
        cases = (
            ({"node_port": "0"}, "node_port", "A port is a number from 1 to 65535."),
            ({"node": self.offline.pk}, "node", "Pick a node of the list."),
            ({"host_port": "30000"}, "host_port", "Pick a port in the range 20000-20009."),
            ({"host_port": "20003"}, "host_port", "already used by spine1:22 in this lab"),
            ({"node_port": "22"}, "node_port", "spine1 already forwards 22/tcp"),
        )
        for change, field, message in cases:
            data = {"node": self.spine.pk, "protocol": "tcp", "node_port": "830", **change}
            with self.subTest(field=field, message=message):
                response = self.client.post(self.url("add"), data, **HTMX)
                self.assertEqual(response.status_code, 422)
                self.assertContains(response, message, status_code=422)
                self.assertContains(response, "is-invalid", status_code=422)
        response = self.client.post(self.url("add"), {"node_port": "179"}, **HTMX)
        self.assertNotContains(response, 'id="fwd-bgp" hidden', status_code=422)
        self.assertContains(response, 'id="fwd-bgp">', status_code=422)
        self.assertContains(response, self.url("hint"), status_code=422)
        response = self.client.post(self.url("add"), {"node_port": "x"})
        self.assertRedirects(
            response, f"/labs/{self.lab.pk}/?tab=access", fetch_redirect_response=False
        )
        self.assertEqual(PortForward.objects.filter(lab=self.lab).count(), 1)

    def test_bgp_warning_follows_the_node_port(self) -> None:
        """The server says whether to warn about BGP for the port typed; no Hyperscript."""
        self.client.force_login(self.owner)
        shown = self.client.get(self.url("hint"), {"node_port": " 179 "}, **HTMX)
        self.assertContains(shown, 'id="fwd-bgp">')
        self.assertIn("HX-Request", shown.headers["Vary"])
        for port in ("22", "1790", ""):
            with self.subTest(port=port):
                hidden = self.client.get(self.url("hint"), {"node_port": port}, **HTMX)
                self.assertContains(hidden, 'id="fwd-bgp" hidden>')
        dialog = self.client.get(self.url("add"), **HTMX)
        self.assertContains(dialog, 'id="fwd-bgp" hidden>')
        self.assertNotContains(dialog, "on input from")
        direct = self.client.get(self.url("hint"))
        self.assertRedirects(
            direct, f"/labs/{self.lab.pk}/?tab=access", fetch_redirect_response=False
        )

    def test_remove_and_discard(self) -> None:
        """Remove is pending on a running lab; Discard and Discard all put the rules back."""
        rule = self.rule()
        added = self.rule(port=830, host_port=20001, status=PENDING_ADD)
        self.set_state(Lab.State.RUNNING)
        self.client.force_login(self.writer)
        response = self.client.post(self.url(f"{rule.pk}/remove"), **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            messages_of(response)[0],
            "Removal saved as pending: spine1:22/tcp → 20000. It still works until the next start"
            " or Apply now.",
        )
        rule.refresh_from_db()
        self.assertEqual(rule.status, PENDING_REMOVE)
        response = self.client.post(self.url(f"{rule.pk}/discard"))
        self.assertRedirects(
            response, f"/labs/{self.lab.pk}/?tab=access", fetch_redirect_response=False
        )
        rule.refresh_from_db()
        self.assertEqual(rule.status, DEPLOYED)
        response = self.client.post(self.url("discard"), **HTMX)
        self.assertEqual(messages_of(response)[-1], "1 pending change discarded")
        self.assertFalse(PortForward.objects.filter(pk=added.pk).exists())
        response = self.client.post(self.url("discard"), **HTMX)
        self.assertEqual(messages_of(response)[-1], "There is no pending change to discard.")
        response = self.client.post(self.url(f"{rule.pk}/discard"), **HTMX)
        self.assertIn("has no pending change", messages_of(response)[-1])

    def test_permissions(self) -> None:
        """Read-only users get 403, strangers 404, on every forward action."""
        rule = self.rule()
        stranger = make_user("stranger")
        other = PortForward.objects.create(
            lab=self.other, node=self.other_node, node_port=22, host_port=20009
        )
        urls = ("add", f"{rule.pk}/remove", f"{rule.pk}/discard", "discard")
        for user, code in ((self.reader, 403), (self.viewer, 403), (stranger, 404)):
            self.client.force_login(user)
            for suffix in urls:
                with (
                    self.subTest(user=user.username, url=suffix),
                    self.assertLogs("django.request", level="WARNING"),
                ):
                    self.assertEqual(self.client.post(self.url(suffix)).status_code, code)
        self.client.force_login(self.owner)
        with self.assertLogs("django.request", level="WARNING"):
            response = self.client.post(self.url(f"{other.pk}/remove"))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(PortForward.objects.count(), 2)


class MapPanelForwardTests(ForwardFixture):
    """The node panel of the map offers "Add port forward"."""

    def panel(self, node) -> str:
        """Return the node panel of ``node``."""
        url = f"/labs/{self.lab.pk}/map/panel?device=node-{node.pk}"
        return self.client.get(url, **HTMX).content.decode()

    def test_add_button(self) -> None:
        """Write users get the button with the node; off the network it is disabled."""
        self.client.force_login(self.owner)
        self.assertIn(f"forwards/add?node={self.spine.pk}&amp;next=map", self.panel(self.spine))
        content = self.panel(self.offline)
        self.assertIn('on the management network first">', content)
        self.assertNotIn("forwards/add", content)
        self.client.force_login(self.reader)
        self.assertNotIn("Add port forward", self.panel(self.spine))

    def test_read_access_says_why_no_terminal(self) -> None:
        """On a deployed lab, read access gets one line instead of Terminal, Console, Logs."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        line = "Terminal, Console and Logs need write access to this lab."
        self.client.force_login(self.reader)
        self.assertIn(line, self.panel(self.spine))
        self.client.force_login(self.owner)
        self.assertNotIn(line, self.panel(self.spine))


class ForwardLabelTests(ForwardFixture):
    """What a rule is called on the pages when it has no description."""

    def test_description_first(self) -> None:
        self.assertEqual(forward_label(self.rule(port=8080, description="Grafana")), "Grafana")

    def test_service_of_the_template(self) -> None:
        """The management service of the template on that port, whatever the port."""
        self.spine.template.services.create(service="gnmi", port=6030)
        self.assertEqual(forward_label(self.rule(port=6030)), "gNMI")

    def test_usual_port_then_the_port(self) -> None:
        self.assertEqual(forward_label(self.rule(port=22)), "SSH")
        self.assertEqual(forward_label(self.rule(port=443, host_port=20001)), "HTTPS")
        self.assertEqual(forward_label(self.rule(port=8080, host_port=20002)), "Port 8080")
        # A UDP port is no usual TCP service.
        self.assertEqual(
            forward_label(self.rule(port=22, protocol=UDP, host_port=20003)), "Port 22"
        )
