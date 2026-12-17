"""External management networks of a host.

The model and its form, the Settings tab panel and its modals, the Docker networks of the
daemon inventory, and the Manage dialog of a lab started by hand on one of them.
"""

import json
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.accounts.roles import Role
from apps.daemonapi.services import receive_inventory
from apps.hosts.models import HostExternalNetwork
from apps.hosts.tests import test_manage
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.hosts.tests.test_manage import fake_diff_ids
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.tests.helpers import make_lab
from apps.operations.models import Operation

#: The Docker network of the host clab-multivendor, as the daemon reports it.
DEVMGMT = {
    "name": "clab-devmgmt",
    "driver": "bridge",
    "subnet": "172.31.0.0/24",
    "gateway": "172.31.0.250",
    "bridge": "br-9e0a2a7bb79a",
    "interfaces": ["ens19"],
    "masquerade": False,
    "containers": [{"name": "pe1", "ipv4": "172.31.0.5"}],
}
EMPTY_INVENTORY = {"images": [], "labs": [], "containers": [], "volumes": [], "ports": []}


def devmgmt(host, **fields) -> HostExternalNetwork:
    """Declare clab-devmgmt on ``host``."""
    values = {"docker_network": "clab-devmgmt", "subnet": "172.31.0.0/24"}
    values.update(fields)
    values.setdefault("gateway", "172.31.0.254")
    return HostExternalNetwork.objects.create(host=host, **values)


class ExternalNetworkModelTests(TestCase):
    """``HostExternalNetwork.clean()``."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host with an isolated lab on 172.20.3.0/24."""
        cls.host = make_host()
        owner = make_user("owner")
        make_lab(owner, cls.host, "isolated", mgmt_subnet="172.20.3.0/24")

    def check(self, **fields) -> dict:
        """Return the errors of a network with ``fields``."""
        values = {"docker_network": "clab-devmgmt", "subnet": "172.31.0.0/24"}
        values.update(fields)
        values.setdefault("gateway", "172.31.0.254")
        network = HostExternalNetwork(host=self.host, **values)
        try:
            network.full_clean()
        except ValidationError as exc:
            return exc.message_dict
        return {}

    def test_valid(self) -> None:
        """A subnet without host bits and a gateway inside it."""
        self.assertEqual(self.check(), {})

    def test_errors(self) -> None:
        """Bad subnet, gateway outside or on the network address, overlap, bad name."""
        self.assertIn("without host bits", self.check(subnet="172.31.0.1/24")["subnet"][0])
        self.assertIn("host address of", self.check(gateway="10.0.0.1")["gateway"][0])
        self.assertIn("host address of", self.check(gateway="172.31.0.0")["gateway"][0])
        self.assertIn(
            "the management subnet of lab isolated",
            self.check(subnet="172.20.0.0/16", gateway="172.20.0.254")["subnet"][0],
        )
        self.assertIn("docker_network", self.check(docker_network="-bad name"))


class InventoryNetworksTests(TestCase):
    """The ``networks`` of the inventory are stored on the host, when the daemon sends them."""

    def test_stored_and_kept_when_left_out(self) -> None:
        """Stored as read; an inventory without the key (older daemon) leaves them alone."""
        host = make_host()
        enroll(host)
        self.assertFalse(host.docker_networks_known)
        noisy = {**DEVMGMT, "gateway": "not an address", "extra": 1}
        receive_inventory(host, {**EMPTY_INVENTORY, "networks": [noisy, {"driver": "x"}]})
        host.refresh_from_db()
        stored = host.docker_network("clab-devmgmt")
        self.assertEqual(stored["gateway"], "")
        self.assertEqual(stored["interfaces"], ["ens19"])
        self.assertEqual(stored["containers"], [{"name": "pe1", "ipv4": "172.31.0.5"}])
        self.assertNotIn("extra", stored)
        receive_inventory(host, EMPTY_INVENTORY)
        host.refresh_from_db()
        self.assertTrue(host.docker_networks_known)
        receive_inventory(host, {**EMPTY_INVENTORY, "networks": []})
        host.refresh_from_db()
        self.assertEqual(host.docker_networks, [])


CLAB_RULES = [
    '-A DOCKER-USER -i br-9e0a2a7bb79a -m comment --comment "set by containerlab" -j ACCEPT',
    '-A DOCKER-USER -o br-9e0a2a7bb79a -m comment --comment "set by containerlab" -j ACCEPT',
]


class NetworkWarningTests(TestCase):
    """Warnings of the host page on a declared external network."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An online host with clab-devmgmt declared; an admin."""
        cls.admin = make_user("admin")
        cls.host = make_host()
        enroll(cls.host)
        devmgmt(cls.host)

    def setUp(self) -> None:
        """Sign the administrator in."""
        self.client.force_login(self.admin)

    def report(self, **fields) -> None:
        """Receive an inventory with clab-devmgmt changed by ``fields``."""
        receive_inventory(self.host, {**EMPTY_INVENTORY, "networks": [{**DEVMGMT, **fields}]})

    def pages(self):
        """Return the Overview and Settings tabs of the host."""
        url = f"/hosts/{self.host.pk}/"
        return self.client.get(url), self.client.get(url, {"tab": "settings"})

    def test_containerlab_rules(self) -> None:
        """Broad rules on the bridge: a warning with the removal commands, on both tabs."""
        bad = "-A DOCKER-USER -i br-x -j ACCEPT; rm -rf /"
        self.report(clab_rules=[*CLAB_RULES, bad, 5])
        stored = self.host.__class__.objects.get(pk=self.host.pk).docker_network("clab-devmgmt")
        self.assertEqual(stored["clab_rules"], CLAB_RULES, "only well-formed rules are kept")
        for page in self.pages():
            self.assertContains(page, 'data-warning="clab-rules"')
            self.assertContains(page, "the segment can reach the isolated labs of this host")
            self.assertContains(
                page,
                "sudo iptables -D DOCKER-USER -o br-9e0a2a7bb79a -m comment --comment"
                " &quot;set by containerlab&quot; -j ACCEPT",
            )
        self.report()
        for page in self.pages():
            self.assertNotContains(page, 'data-warning="clab-rules"')

    def test_no_host_interface(self) -> None:
        """A declared network whose bridge lost its NIC: a warning with the hint to persist it."""
        self.report(interfaces=[])
        for page in self.pages():
            self.assertContains(page, 'data-warning="no-interface"')
            self.assertContains(page, "No host interface in the bridge of clab-devmgmt")
            self.assertContains(page, "admin guide 4.1.1")
        self.assertContains(self.pages()[1], 'badge--rose">No host interface')
        self.report()
        for page in self.pages():
            self.assertNotContains(page, 'data-warning="no-interface"')


class SettingsPanelTests(TestCase):
    """The panel of the Settings tab and its modals (administrators)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An online host reporting clab-devmgmt and another network; an admin."""
        cls.admin = make_user("admin")
        cls.lab_user = make_user("lu", Role.LAB_USER)
        cls.host = make_host()
        enroll(cls.host)
        other = {**DEVMGMT, "name": "other-net", "subnet": "10.9.0.0/24", "interfaces": []}
        cls.host.docker_networks = [DEVMGMT, other]
        cls.host.save()
        cls.base = f"/hosts/{cls.host.pk}/networks"

    def setUp(self) -> None:
        """Sign the administrator in."""
        self.client.force_login(self.admin)

    def test_panel(self) -> None:
        """Declared networks with their state; the other Docker networks can be declared."""
        devmgmt(self.host, description="Proxmox vmbr1")
        missing = devmgmt(
            self.host, docker_network="gone", subnet="10.8.0.0/24", gateway="10.8.0.1"
        )
        response = self.client.get(f"/hosts/{self.host.pk}/", {"tab": "settings"})
        self.assertContains(response, "External management networks")
        self.assertContains(response, 'data-network="clab-devmgmt"')
        self.assertContains(response, "Proxmox vmbr1")
        self.assertContains(response, 'bridged to <span class="ns-mono">ens19</span>')
        self.assertNotContains(response, "node addresses in")
        self.assertContains(response, "Missing on the host")
        self.assertContains(response, f"{self.base}/new?name=other-net")
        self.assertContains(response, f"{self.base}/{missing.pk}/delete")
        self.host.docker_networks = [{**DEVMGMT, "ip_range": "172.31.0.128/26"}]
        self.host.save()
        response = self.client.get(f"/hosts/{self.host.pk}/", {"tab": "settings"})
        self.assertContains(
            response, 'node addresses in <span class="ns-mono">172.31.0.128/26</span>'
        )

    def test_add_edit_remove(self) -> None:
        """Add from the inventory suggestion, edit, then remove."""
        modal = self.client.get(f"{self.base}/new", {"name": "clab-devmgmt"}, **HTMX)
        self.assertContains(modal, 'value="172.31.0.0/24"')
        self.assertContains(modal, "Not isolated")
        data = {
            "docker_network": "clab-devmgmt",
            "subnet": "172.31.0.0/24",
            "gateway": "172.31.0.254",
        }
        response = self.client.post(f"{self.base}/new", data, **HTMX)
        # In place: the networks panel out of band, a toast; the host form is not reloaded.
        self.assertNotIn("HX-Redirect", response.headers)
        self.assertContains(response, 'id="host-external-networks" hx-swap-oob="true"')
        self.assertContains(response, 'data-network="clab-devmgmt"')
        self.assertNotContains(response, 'name="port_range"')
        notify = json.loads(response.headers["HX-Trigger"])["notify"]
        self.assertEqual(notify["message"], "External network clab-devmgmt added")
        self.assertIn("close-modal", json.loads(response.headers["HX-Trigger-After-Settle"]))
        network = self.host.external_networks.get()
        again = self.client.post(f"{self.base}/new", data, **HTMX)
        self.assertEqual(again.status_code, 422)
        self.assertContains(again, "already an external network", status_code=422)
        bad = self.client.post(
            f"{self.base}/new", {**data, "docker_network": "x", "gateway": "1.1.1.1"}, **HTMX
        )
        self.assertContains(bad, "host address of", status_code=422)
        edit = self.client.post(
            f"{self.base}/{network.pk}/edit", {**data, "description": "core"}, **HTMX
        )
        self.assertContains(edit, "core")
        network.refresh_from_db()
        self.assertEqual(network.description, "core")
        removed = self.client.post(f"{self.base}/{network.pk}/delete", **HTMX)
        self.assertFalse(HostExternalNetwork.objects.exists())
        self.assertContains(removed, "No external network")
        plain = self.client.post(f"{self.base}/new", data)
        self.assertRedirects(
            plain, f"/hosts/{self.host.pk}/?tab=settings", fetch_redirect_response=False
        )

    def test_in_use(self) -> None:
        """Name and subnet locked while a lab uses it; removal refused with the lab named."""
        network = devmgmt(self.host)
        lab = make_lab(self.admin, self.host, "multivendor")
        lab.mgmt_external, lab.mgmt_subnet = network, network.subnet
        lab.save()
        data = {"docker_network": "renamed", "subnet": "10.1.0.0/24", "gateway": "172.31.0.253"}
        refused = self.client.post(f"{self.base}/{network.pk}/edit", data, **HTMX)
        self.assertContains(refused, "Labs use this network", status_code=422)
        network.refresh_from_db()
        self.assertEqual(network.gateway, "172.31.0.254")
        # The dialog does not post the locked fields: the gateway changes.
        self.client.post(f"{self.base}/{network.pk}/edit", {"gateway": "172.31.0.253"}, **HTMX)
        network.refresh_from_db()
        self.assertEqual(
            (network.docker_network, network.subnet, network.gateway),
            ("clab-devmgmt", "172.31.0.0/24", "172.31.0.253"),
        )
        modal = self.client.get(f"{self.base}/{network.pk}/delete", **HTMX)
        self.assertContains(modal, "cannot be removed")
        self.assertContains(modal, "multivendor")
        refused = self.client.post(f"{self.base}/{network.pk}/delete", **HTMX)
        self.assertEqual(refused.status_code, 422)
        self.assertTrue(HostExternalNetwork.objects.exists())

    def test_administrators_only(self) -> None:
        """A lab user gets 403; opened directly, the modal goes back to the tab."""
        self.client.force_login(self.lab_user)
        self.assertEqual(self.client.get(f"{self.base}/new", **HTMX).status_code, 403)
        self.client.force_login(self.admin)
        self.assertRedirects(
            self.client.get(f"{self.base}/new"), f"/hosts/{self.host.pk}/?tab=settings"
        )


@mock.patch("apps.hosts.services.manage.diff_ids", fake_diff_ids)
@mock.patch("apps.daemonapi.services.host_images.diff_ids", fake_diff_ids)
class ManageExternalTests(TestCase):
    """Manage of a lab started by hand on clab-devmgmt, declared on the host."""

    # Not imported by name: the test runner would run ManageTests a second time.
    read = test_manage.ManageTests.read
    make_c8000v = test_manage.ManageTests.make_c8000v

    @classmethod
    def setUpTestData(cls) -> None:
        """The fixture of ``ManageTests``, plus clab-devmgmt declared and reported."""
        test_manage.ManageTests.setUpTestData.__func__(cls)
        cls.network = devmgmt(cls.host)
        cls.host.docker_networks = [DEVMGMT]
        cls.host.save()

    def setUp(self) -> None:
        """Sign in as the lab user."""
        self.client.force_login(self.lab_user)

    def test_external_by_default_without_readdressing(self) -> None:
        """The dialog proposes clab-devmgmt and the addresses of today; Manage keeps them."""
        self.make_c8000v()
        operation = self.read()
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        proposal = response.context["proposal"]
        self.assertEqual(proposal.external, self.network)
        self.assertEqual(str(proposal.subnet), "172.31.0.0/24")
        rows = {row.name: row for row in proposal.nodes}
        self.assertEqual(rows["r1-srl"].proposed, "172.31.0.20")
        self.assertEqual(rows["r1-srl"].old_in_config, [])
        self.assertContains(response, "No re-addressing: external network clab-devmgmt")
        self.assertNotContains(response, "Startup configurations with an old management address")
        self.assertNotContains(response, "Management network not imported")

        refused = self.client.post(
            self.url,
            {
                "operation": operation.pk,
                "subnet": "172.31.0.0/24",
                "name": "multivendor-ns",
                "mgmt_network": str(self.network.pk),
                "addr_r1-srl": "172.31.0.254",
                "addr_r2-ceos": "172.31.0.250",
                "addr_r4-xe": "172.31.0.23",
            },
            **HTMX,
        )
        self.assertContains(refused, "is the gateway of the management network", status_code=422)
        self.assertContains(refused, "is the address of the host on the network", status_code=422)

        response = self.client.post(
            self.url,
            {
                "operation": operation.pk,
                "subnet": "172.31.0.0/24",
                "name": "multivendor-ns",
                "mgmt_network": str(self.network.pk),
                "addr_r1-srl": "172.31.0.20",
                "addr_r2-ceos": "172.31.0.21",
                "addr_r4-xe": "172.31.0.23",
            },
            **HTMX,
        )
        lab = Lab.objects.get(name="multivendor-ns")
        self.assertEqual(response.headers["HX-Redirect"], f"/labs/{lab.pk}/")
        self.assertEqual((lab.mgmt_external, lab.mgmt_subnet), (self.network, "172.31.0.0/24"))
        nodes = {node.name: node for node in lab.nodes.all()}
        self.assertEqual(nodes["r1-srl"].mgmt_ipv4, "172.31.0.20")
        self.assertEqual(nodes["r1-srl"].mgmt_mode, Node.MgmtMode.FIXED)
        self.assertIn("172.31.0.20/24", NodeConfig.objects.get(node=nodes["r1-srl"]).content)
        # Nothing reserved in the pool.
        self.assertFalse(Lab.objects.filter(mgmt_subnet__startswith="172.22.").exists())

    def test_isolated_choice_readdresses(self) -> None:
        """Picking Isolated in the dialog gives the usual re-addressing proposal."""
        operation = self.read()
        response = self.client.get(
            self.url, {"operation": operation.pk, "mgmt_network": "isolated"}, **HTMX
        )
        proposal = response.context["proposal"]
        self.assertIsNone(proposal.external)
        self.assertEqual(str(proposal.subnet), "172.22.0.0/24")
        self.assertEqual({r.name: r.proposed for r in proposal.nodes}["r1-srl"], "172.22.0.20")
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.UNMANAGED_READ).exists())
