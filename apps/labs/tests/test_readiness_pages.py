"""Node readiness on the pages: map, Nodes and Access tabs, lab head."""

from django.urls import reverse
from django.utils import timezone

from apps.labs.models import Lab, Node
from apps.labs.tests.test_readiness import ReadinessTestCase


class ReadinessPageTests(ReadinessTestCase):
    """What the map, the Nodes and Access tabs and the head of the lab page show."""

    def setUp(self) -> None:
        """Sign in as the owner; r1 booting, r2 ready (SSH), web running without probe."""
        self.client.force_login(self.user)
        now = timezone.now()
        Node.objects.filter(lab=self.lab, name="r1").update(
            health="starting", health_since=now, ssh_ready=False, ssh_checked_at=now
        )
        Node.objects.filter(lab=self.lab, name="r2").update(ssh_ready=True, ssh_checked_at=now)

    def test_map_state(self) -> None:
        data = self.client.get(reverse("labs:map-state", args=[self.lab.pk])).json()
        devices = {d["id"]: d for d in data["devices"]}
        r1, r2, web = (devices[f"node-{self.node(n).pk}"] for n in ("r1", "r2", "web"))
        self.assertEqual((r1["status"], r1["health"], r1["sshReady"], r1["ready"]),
                         ("booting", "starting", False, False))  # fmt: skip
        self.assertEqual((r2["status"], r2["sshReady"], r2["ready"]), ("up", True, True))
        self.assertEqual((web["status"], web["sshReady"], web["ready"]), ("up", None, True))
        rows = {row["key"]: row["value"] for row in r1["tooltip"]["rows"]}
        self.assertIn("Booting since", rows)
        self.assertTrue(rows["SSH"].startswith("no answer yet (checked "))
        rows = {row["key"]: row["value"] for row in r2["tooltip"]["rows"]}
        self.assertTrue(rows["SSH"].startswith("ready (checked "))
        self.assertEqual(data["lab"]["ready"], {"ready": 2, "total": 3, "waiting": ["r1"]})

    def test_booting_link_is_up(self) -> None:
        from apps.labs.services.netmap import link_status

        self.assertEqual(link_status("booting", "up"), "up")
        self.assertEqual(link_status("booting", "down"), "down")

    def test_nodes_tab(self) -> None:
        html = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes").content
        html = html.decode()
        self.assertIn('<span class="badge--blue" title="The container runs; its Docker health is'
                      " starting since", html)  # fmt: skip
        self.assertIn('>Booting</span> <span class="ns-muted ns-nowrap">since ', html)
        self.assertIn(">No SSH yet</span>", html)
        self.assertIn(">SSH ready</span>", html)
        self.assertIn(">Ready</span>", html)
        self.assertIn(">SSH not checked</span>", html)  # under the state, no SSH column
        self.assertIn("<b>2 / 3</b> nodes ready", html)
        self.assertIn("Not ready yet (booting, or no SSH answer): r1", html)

    def test_nodes_tab_and_map_panel(self) -> None:
        html = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(html, ">SSH ready</span>")
        panel = self.client.get(
            reverse("labs:map-panel", args=[self.lab.pk]),
            {"device": f"node-{self.node('r1').pk}"},
            headers={"HX-Request": "true"},
        )
        self.assertContains(panel, ">Booting</span>")
        self.assertContains(panel, "<dt>SSH</dt>")

    def test_head_redrawn_when_ready_count_changes(self) -> None:
        from apps.labs.views.common import head_key

        before = head_key(self.lab, None)
        Node.objects.filter(lab=self.lab, name="r1").update(health="healthy", ssh_ready=True)
        self.assertNotEqual(head_key(self.lab, None), before)
        html = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(html, "<b>3</b> nodes")
        self.assertNotContains(html, "nodes ready")

    def test_stopped_lab_shows_nothing(self) -> None:
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        html = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertNotContains(html, "Booting")
        self.assertNotContains(html, "SSH ready")

    def test_services_on_the_nodes_tab_and_map_panel(self) -> None:
        """Each forwarded management service shows its check: ok, down, or not checked."""
        from apps.labs.models import PortForward

        r2 = self.node("r2")
        r2.template.services.all().delete()
        r2.template.services.create(service="ssh", port=22)
        r2.template.services.create(service="gnmi", port=57400)
        for number, port in enumerate((22, 57400)):
            PortForward.objects.create(
                lab=self.lab, node=r2, node_port=port, protocol="tcp", host_port=20200 + number
            )
        Node.objects.filter(pk=r2.pk).update(service_ports={"22/tcp": True, "57400/tcp": False})
        html = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(html, '<div class="lab-services">')
        self.assertContains(html, '<span class="badge--rose"')
        self.assertContains(html, ">gNMI down</span>")
        self.assertNotContains(html, ">SSH</span>")
        panel = self.client.get(
            reverse("labs:map-panel", args=[self.lab.pk]),
            {"device": f"node-{r2.pk}"},
            headers={"HX-Request": "true"},
        )
        self.assertContains(panel, "<dt>Services</dt>")
        self.assertContains(panel, ">gNMI down</span>")
