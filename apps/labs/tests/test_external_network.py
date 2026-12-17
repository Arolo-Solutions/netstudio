"""Labs on an external management network of their host.

The generated topology and the ``lab.deploy`` payload, the addresses (automatic ones skip
what is on the network), validation, the start checks, the lab dialogs (new, import,
settings, duplicate) and the pool allocation that never takes the external subnet.
"""

import yaml
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.hosts.models import Host, HostExternalNetwork
from apps.hosts.services import subnet_pool_error
from apps.hosts.tests.test_external_networks import DEVMGMT, devmgmt
from apps.labs.models import Lab, Node
from apps.labs.services.addressing import allocate_lab_subnet
from apps.labs.services.duplicate import duplicate_lab
from apps.labs.services.external import external_blocker, set_mgmt_network, taken_addresses
from apps.labs.services.topology import save_topology, validate
from apps.labs.tests.helpers import HTMX, make_host, make_lab
from apps.labs.tests.topology_data import node, payload
from apps.operations.models import Job
from apps.operations.services import LabActionRefused, start_blocker
from apps.operations.tests.test_labs import LabTestCase

TOPOLOGY = """name: multivendor
mgmt:
  network: clab-devmgmt
  ipv4-subnet: 172.31.0.0/24
topology:
  nodes:
    r1:
      kind: nokia_srlinux
      image: ghcr.io/nokia/srlinux:25.7.1
      mgmt-ipv4: 172.31.0.20
    r2:
      kind: nokia_srlinux
      image: ghcr.io/nokia/srlinux:25.7.1
      mgmt-ipv4: 172.31.0.254
"""


class ExternalLabTestCase(LabTestCase):
    """The two-router lab of ``LabTestCase`` on clab-devmgmt, reported by the inventory."""

    def setUp(self) -> None:
        """Declare and report clab-devmgmt; put the lab on it, spine1 fixed at .20."""
        super().setUp()
        self.network = devmgmt(self.host)
        self.host.docker_networks = [DEVMGMT]
        self.host.save()
        set_mgmt_network(self.lab, self.network)
        self.lab.save()
        self.lab.nodes.filter(name="spine1").update(
            mgmt_mode=Node.MgmtMode.FIXED, mgmt_ipv4="172.31.0.20"
        )
        self.lab.refresh_from_db()


class RenderAndStartTests(ExternalLabTestCase):
    """The YAML, the payload, the addresses and the start checks."""

    def test_yaml_and_payload(self) -> None:
        """mgmt.network is the Docker network, with its subnet and gateway; external flag."""
        operation = self.start()
        deploy = operation.jobs.get(type=Job.Type.LAB_DEPLOY).payload
        self.assertEqual(deploy["network"], {"outbound": False, "external": True})
        mgmt = yaml.safe_load(deploy["yaml"])["mgmt"]
        self.assertEqual(
            mgmt,
            {
                "network": "clab-devmgmt",
                "ipv4-subnet": "172.31.0.0/24",
                "ipv4-gw": "172.31.0.254",
                "external-access": False,
            },
        )
        nodes = {n.name: n.mgmt_ipv4 for n in self.lab.nodes.all()}
        self.assertEqual(nodes, {"spine1": "172.31.0.20", "leaf1": "172.31.0.11"})

    def test_automatic_addresses_skip_the_segment(self) -> None:
        """Gateway, host, another lab on the network and the containers seen are skipped."""
        other = make_lab(self.user, self.host, "firewalls")
        set_mgmt_network(other, self.network)
        other.save()
        save_topology(
            other,
            payload([node("new-1", "fw1", mgmt_mode="fixed", mgmt_ipv4="172.31.0.11")]),
            self.user,
            None,
        )
        self.host.docker_networks = [
            {**DEVMGMT, "containers": [{"name": "clab-old-r9", "ipv4": "172.31.0.12"}]}
        ]
        self.host.save()
        self.lab.refresh_from_db()
        taken = {str(a): who for a, who in taken_addresses(self.lab).items()}
        self.assertEqual(taken["172.31.0.254"], "the gateway of clab-devmgmt")
        self.assertEqual(taken["172.31.0.250"], f"host {self.host.name}")
        self.assertEqual(taken["172.31.0.11"], "node fw1 of lab firewalls")
        self.assertEqual(taken["172.31.0.12"], "container clab-old-r9")
        self.start()
        self.assertEqual(self.lab.nodes.get(name="leaf1").mgmt_ipv4, "172.31.0.13")

    def test_automatic_addresses_stay_in_the_ip_range(self) -> None:
        """A network with an --ip-range: automatic addresses are taken in it (containerlab
        refuses a management address outside it), from its first address."""
        self.host.docker_networks = [{**DEVMGMT, "ip_range": "172.31.0.128/26"}]
        self.host.save()
        self.lab.nodes.filter(name="spine1").update(mgmt_ipv4="172.31.0.130")
        self.lab.refresh_from_db()
        self.start()
        self.assertEqual(self.lab.nodes.get(name="leaf1").mgmt_ipv4, "172.31.0.128")

    def test_kept_address_outside_the_ip_range_is_replaced(self) -> None:
        """An automatic address kept from a run before the range changed is allocated again."""
        self.host.docker_networks = [{**DEVMGMT, "ip_range": "172.31.0.128/26"}]
        self.host.save()
        self.lab.nodes.filter(name="spine1").update(mgmt_ipv4="172.31.0.130")
        self.lab.nodes.filter(name="leaf1").update(mgmt_ipv4="172.31.0.11")
        self.lab.refresh_from_db()
        self.start()
        self.assertEqual(self.lab.nodes.get(name="leaf1").mgmt_ipv4, "172.31.0.128")

    def test_full_ip_range_refuses_the_start(self) -> None:
        """No free address left in the range: the start says so."""
        self.host.docker_networks = [{**DEVMGMT, "ip_range": "172.31.0.20/32"}]
        self.host.save()
        self.lab.refresh_from_db()
        with self.assertRaisesMessage(LabActionRefused, "172.31.0.20/32"):
            self.start()

    def test_missing_network_refuses_the_start(self) -> None:
        """Missing on the host (inventory): refused with the reason; unknown: allowed."""
        self.host.docker_networks = []
        self.host.save()
        self.lab.refresh_from_db()
        self.assertIn("The Docker network clab-devmgmt is missing on host", start_blocker(self.lab))
        with self.assertRaisesMessage(LabActionRefused, "is missing on host"):
            self.start()
        self.host.docker_networks = None
        self.host.save()
        self.lab.refresh_from_db()
        self.assertEqual(external_blocker(self.lab), "")

    def test_address_clash_refuses_the_start(self) -> None:
        """A fixed address held by a container of the network (the lab started by hand)."""
        self.host.docker_networks = [
            {**DEVMGMT, "containers": [{"name": "clab-multivendor-r1", "ipv4": "172.31.0.20"}]}
        ]
        self.host.save()
        self.lab.refresh_from_db()
        message = "spine1 172.31.0.20 is used by container clab-multivendor-r1"
        self.assertIn(message, start_blocker(self.lab))
        with self.assertRaisesMessage(LabActionRefused, message):
            self.start()
        # The containers of the lab itself do not count.
        self.host.docker_networks = [
            {**DEVMGMT, "containers": [{"name": "clab-dc-fabric-spine1", "ipv4": "172.31.0.20"}]}
        ]
        self.host.save()
        self.lab.refresh_from_db()
        self.assertEqual(external_blocker(self.lab), "")

    def test_validation(self) -> None:
        """The gateway and the host address are refused; .1 is a node address there."""
        for address, code in (
            ("172.31.0.254", "mgmt_address_gateway"),
            ("172.31.0.250", "mgmt_address_host"),
        ):
            self.lab.nodes.filter(name="spine1").update(mgmt_ipv4=address)
            codes = {issue.code for issue in validate(self.lab).errors}
            self.assertIn(code, codes)
        self.lab.nodes.filter(name="spine1").update(mgmt_ipv4="172.31.0.1")
        self.assertTrue(validate(self.lab).ok, validate(self.lab).errors)

    def test_validation_ip_range(self) -> None:
        """A fixed address outside the --ip-range of the network is refused, with the range."""
        self.host.docker_networks = [{**DEVMGMT, "ip_range": "172.31.0.128/26"}]
        self.host.save()
        self.lab.refresh_from_db()
        errors = {issue.code: issue.message for issue in validate(self.lab).errors}
        self.assertIn("mgmt_address_out_of_range", errors)
        self.assertIn("172.31.0.128/26", errors["mgmt_address_out_of_range"])
        for address in ("172.31.0.128", "172.31.0.191"):
            self.lab.nodes.filter(name="spine1").update(mgmt_ipv4=address)
            codes = {issue.code for issue in validate(self.lab).errors}
            self.assertNotIn("mgmt_address_out_of_range", codes)
        # No range reported (the whole subnet, or an older daemon): no check.
        self.host.docker_networks = [DEVMGMT]
        self.host.save()
        self.lab.nodes.filter(name="spine1").update(mgmt_ipv4="172.31.0.20")
        self.lab.refresh_from_db()
        self.assertTrue(validate(self.lab).ok, validate(self.lab).errors)

    def test_pool_never_takes_the_external_subnet(self) -> None:
        """The pool skips an external subnet; the pool check ignores external labs."""
        host = make_host("other", mgmt_pool="172.31.0.0/23")
        devmgmt(host)
        from django.db import transaction

        with transaction.atomic():
            self.assertEqual(str(allocate_lab_subnet(host)), "172.31.1.0/24")
        self.assertEqual(subnet_pool_error(self.host, "172.20.0.0/16"), "")

    def test_lab_page_and_start_dialog_say_not_isolated(self) -> None:
        """The callout on the lab page, the settings and the start dialog."""
        self.client.force_login(self.user)
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertContains(page, "Management network clab-devmgmt: not isolated")
        settings_tab = self.client.get(
            reverse("labs:detail", args=[self.lab.pk]), {"tab": "settings"}
        )
        self.assertContains(settings_tab, "External, not isolated")
        self.assertContains(settings_tab, "Does not apply: no NAT")
        dialog = self.client.get(reverse("labs:start", args=[self.lab.pk]), **HTMX)
        self.assertContains(dialog, 'id="start-external"')

    def test_duplicate(self) -> None:
        """Same host: the same network; another host: isolated, fixed address made automatic."""
        copy = duplicate_lab(self.lab, name="copy", host=self.host, user=self.user)
        self.assertEqual((copy.mgmt_external, copy.mgmt_subnet), (self.network, "172.31.0.0/24"))
        other = make_host("lab-host-2", mgmt_pool="172.21.0.0/16")
        away = duplicate_lab(self.lab, name="away", host=other, user=self.user)
        self.assertIsNone(away.mgmt_external)
        self.assertEqual(away.mgmt_subnet, "")
        self.assertEqual(away.addresses_made_automatic, ["spine1"])


class LabDialogTests(LabTestCase):
    """New lab, import and the Settings tab with an external network on the host."""

    def setUp(self) -> None:
        """Declare clab-devmgmt on the host; sign the lab user in."""
        super().setUp()
        self.network = devmgmt(self.host)
        self.client.force_login(self.user)

    def test_new_lab(self) -> None:
        """The dialog offers the network of the host; the lab is created on it."""
        dialog = self.client.get(reverse("labs:new"), **HTMX)
        self.assertContains(dialog, "External: clab-devmgmt, no NAT")
        self.assertContains(dialog, "Isolated (NAT)")
        data = {"name": "ext", "host": self.host.pk, "mgmt_network": str(self.network.pk)}
        self.client.post(reverse("labs:new"), data, **HTMX)
        lab = Lab.objects.get(name="ext")
        self.assertEqual((lab.mgmt_external, lab.mgmt_subnet), (self.network, "172.31.0.0/24"))
        other = make_host("lab-host-2", mgmt_pool="172.21.0.0/16", status=Host.Status.ONLINE)
        refused = self.client.post(
            reverse("labs:new"),
            {"name": "x", "host": other.pk, "mgmt_network": str(self.network.pk)},
            **HTMX,
        )
        self.assertContains(refused, "an external network of lab-host-2", status_code=422)

    def import_file(self, **fields):
        """Post the multivendor topology to the Import dialog."""
        upload = SimpleUploadedFile("multivendor.clab.yml", TOPOLOGY.encode())
        data = {"file": upload, "host": self.host.pk, "name": "", **fields}
        return self.client.post(reverse("labs:import"), data, **HTMX)

    def test_import_as_in_the_file(self) -> None:
        """The file names clab-devmgmt: external, .20 kept, the gateway made automatic."""
        self.assertEqual(self.import_file().status_code, 204)
        lab = Lab.objects.get(name="multivendor")
        self.assertEqual(lab.mgmt_external, self.network)
        nodes = {n.name: (n.mgmt_mode, n.mgmt_ipv4) for n in lab.nodes.all()}
        self.assertEqual(nodes["r1"], (Node.MgmtMode.FIXED, "172.31.0.20"))
        self.assertEqual(nodes["r2"], (Node.MgmtMode.AUTO, None))

    def test_import_isolated(self) -> None:
        """Isolated: the subnet comes from the pool and the addresses move into it."""
        self.import_file(mgmt_network="isolated")
        lab = Lab.objects.get(name="multivendor")
        self.assertIsNone(lab.mgmt_external)
        self.assertTrue(lab.mgmt_subnet.startswith("172.20."))
        self.assertTrue(lab.nodes.get(name="r1").mgmt_ipv4.endswith(".20"))

    def test_settings_switch(self) -> None:
        """Isolated to external and back while draft; refused once deployed."""
        url = reverse("labs:network", args=[self.lab.pk])
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]), {"tab": "settings"})
        self.assertContains(tab, "External: clab-devmgmt (172.31.0.0/24)")
        self.client.post(url, {"mgmt_network": str(self.network.pk), "mgmt_outbound": "on"}, **HTMX)
        self.lab.refresh_from_db()
        self.assertEqual(
            (self.lab.mgmt_external, self.lab.mgmt_subnet), (self.network, "172.31.0.0/24")
        )
        self.client.post(url, {"mgmt_network": "isolated", "mgmt_outbound": "on"}, **HTMX)
        self.lab.refresh_from_db()
        self.assertEqual((self.lab.mgmt_external, self.lab.mgmt_subnet), (None, ""))
        other = HostExternalNetwork.objects.create(
            host=make_host("lab-host-2", mgmt_pool="172.21.0.0/16"),
            docker_network="n",
            subnet="10.0.0.0/24",
            gateway="10.0.0.1",
        )
        refused = self.client.post(url, {"mgmt_network": str(other.pk)}, **HTMX)
        self.assertEqual(refused.status_code, 422)
