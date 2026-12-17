"""What the labs of a host use: counts, tabs, delete and edit guards."""

from django.conf import settings
from django.test import TestCase

from apps.hosts.models import Host
from apps.hosts.services import HostInUse, delete_host
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.labs.models import Lab, PortForward
from apps.labs.tests.helpers import make_app_template, make_lab, make_node

TAB = {**HTMX, "HTTP_HX_TARGET": "tab-content"}


class LabUsageTests(TestCase):
    """lab-host-1 holds a running lab with a forward and a subnet, and a draft lab."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An online host with two labs, an empty host."""
        cls.admin = make_user("admin")
        cls.host = make_host("lab-host-1")
        enroll(cls.host)
        cls.empty = make_host("lab-host-2")
        enroll(cls.empty)
        owner = make_user("bob", role=None)
        cls.running = make_lab(owner, cls.host, "evpn-fabric", mgmt_subnet="172.20.3.0/24")
        Lab.objects.filter(pk=cls.running.pk).update(state=Lab.State.RUNNING)
        cls.draft = make_lab(owner, cls.host, "studio-test")
        node = make_node(cls.running, make_app_template(), "spine1")
        PortForward.objects.create(
            lab=cls.running,
            node=node,
            node_port=22,
            host_port=20443,
            description="SSH",
            status=PortForward.Status.DEPLOYED,
        )
        cls.url = f"/hosts/{cls.host.pk}/"

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    # Counts and tabs.

    def test_deployed_lab_count(self) -> None:
        """Only labs with something on the host count: the draft does not."""
        self.assertEqual(self.host.deployed_lab_count, 1)
        self.assertEqual(self.empty.deployed_lab_count, 0)

    def test_list_counts_deployed_labs(self) -> None:
        """The list shows the deployed labs per host and the total in the KPI."""
        response = self.client.get("/hosts/")
        self.assertContains(response, '<td class="p2-num hs-nowrap">1</td>')
        self.assertEqual(response.context["deployed_labs"], 1)
        rows = self.client.get("/hosts/", {"q": "lab-host-1"}, **HTMX)
        self.assertContains(rows, '<td class="p2-num hs-nowrap">1</td>')

    def test_list_has_an_offline_tile(self) -> None:
        """The Offline tile is always there, rose while a host is offline."""
        response = self.client.get("/hosts/")
        self.assertContains(response, '<div class="kpi kpi--gray" id="hosts-offline">')
        Host.objects.filter(pk=self.empty.pk).update(status=Host.Status.OFFLINE)
        response = self.client.get("/hosts/")
        self.assertContains(response, '<div class="kpi kpi--rose" id="hosts-offline">')
        self.assertContains(response, "no heartbeat: lab states unknown")

    def test_summary_and_labs_tab(self) -> None:
        """The Labs tab, with deployed and assigned labs in the summary."""
        response = self.client.get(self.url, {"tab": "labs"})
        self.assertEqual(response.context["tab"], "labs")
        summary = '<div class="v">1 <span class="badge--soft">2 assigned</span>'
        self.assertContains(response, summary)
        self.assertContains(response, "evpn-fabric")
        self.assertContains(response, "172.20.3.0/24")
        self.assertContains(response, "at first start")

    def test_ports_and_subnets_tabs(self) -> None:
        """Port forwards in use and management subnets in use, as fragments."""
        ports = self.client.get(self.url, {"tab": "ports"}, **TAB)
        self.assertTemplateUsed(ports, "host/partials/tab_ports.html")
        self.assertContains(ports, "20443")
        self.assertContains(ports, "22/tcp")
        subnets = self.client.get(self.url, {"tab": "subnets"}, **TAB)
        self.assertTemplateUsed(subnets, "host/partials/tab_subnets.html")
        self.assertContains(subnets, "172.20.3.0/24")
        self.assertNotContains(subnets, "studio-test")

    # Delete (only when no lab is assigned).

    def test_settings_names_the_assigned_labs(self) -> None:
        """The Delete host card names the labs and has no active button."""
        response = self.client.get(self.url, {"tab": "settings"}, **TAB)
        self.assertContains(response, "2 labs are assigned to this host")
        self.assertContains(response, "evpn-fabric, studio-test")
        self.assertContains(response, settings.EDITION.keep_labs_hint)
        self.assertNotContains(response, "No lab is assigned to this host")
        self.assertNotContains(response, f'hx-get="/hosts/{self.host.pk}/delete"')
        empty = self.client.get(f"/hosts/{self.empty.pk}/", {"tab": "settings"}, **TAB)
        self.assertContains(empty, "No lab is assigned to this host")

    def test_delete_refused_while_labs_are_assigned(self) -> None:
        """The delete is refused with a message, never a 500, and the host stays."""
        modal = self.client.get(f"{self.url}delete", **HTMX)
        self.assertContains(modal, "2 labs are assigned to this host")
        response = self.client.post(f"{self.url}delete", {"confirm": "lab-host-1"}, **HTMX)
        self.assertContains(response, "2 labs are assigned to this host", status_code=422)
        response = self.client.post(f"{self.url}delete", {"confirm": "lab-host-1"})
        self.assertRedirects(response, f"{self.url}?tab=settings", fetch_redirect_response=False)
        self.assertTrue(Host.objects.filter(pk=self.host.pk).exists())

    def test_delete_service_refuses(self) -> None:
        """``delete_host`` raises ``HostInUse`` for a host with labs."""
        with self.assertRaises(HostInUse):
            delete_host(self.host)

    # Edit (the port range and subnet pool cannot shrink below what labs use).

    def _settings(self, **changes) -> dict:
        """Return the Settings form of lab-host-1 with ``changes``."""
        data = {
            "name": "lab-host-1",
            "description": "",
            "address": "lab-host-1.example.com",
            "public_address": "",
            "port_range": "20000-29999",
            "mgmt_pool": "172.20.0.0/16",
            "note": "",
        }
        return {**data, **changes}

    def test_edit_refuses_a_range_without_the_used_ports(self) -> None:
        """A range that leaves out port 20443 is refused on the field; nothing is saved."""
        response = self.client.post(
            f"{self.url}edit", self._settings(port_range="30000-30010"), **HTMX
        )
        self.assertContains(response, "Port 20443 is in use", status_code=422)
        self.assertIn("port_range", response.context["form"].errors)
        self.assertEqual(Host.objects.get(pk=self.host.pk).port_range, "20000-29999")

    def test_edit_refuses_a_pool_without_the_lab_subnets(self) -> None:
        """A pool that loses 172.20.3.0/24 is refused on the field; nothing is saved."""
        response = self.client.post(
            f"{self.url}edit", self._settings(mgmt_pool="10.99.0.0/24"), **HTMX
        )
        self.assertContains(response, "172.20.3.0/24", status_code=422)
        self.assertIn("mgmt_pool", response.context["form"].errors)
        self.assertEqual(Host.objects.get(pk=self.host.pk).mgmt_pool, "172.20.0.0/16")

    def test_edit_accepts_a_smaller_range_and_pool_that_keep_what_is_used(self) -> None:
        """Shrinking is fine while the used ports and subnets stay inside."""
        data = self._settings(port_range="20400-20500", mgmt_pool="172.20.0.0/22")
        response = self.client.post(f"{self.url}edit", data, **HTMX)
        self.assertEqual(response.status_code, 204)
        host = Host.objects.get(pk=self.host.pk)
        self.assertEqual((host.port_range, host.mgmt_pool), ("20400-20500", "172.20.0.0/22"))
