"""Manage a lab started by hand.

The daemon side of the read is ``lab.read_topology``; its recorded result is the one of
``tests/contract/read-topology.json``, so these tests read what the Go daemon answers.
"""

import json
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image
from apps.daemonapi.payloads import BadPayload, read_host_topology
from apps.daemonapi.services import receive_inventory
from apps.hosts.models import Host, UnmanagedLab
from apps.hosts.services.manage import build_proposal, library_image, read_result
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.labs.models import Lab, Node, NodeConfig, NodeFile
from apps.labs.tests.helpers import make_lab
from apps.operations.models import Job, Operation
from apps.operations.services import claim_job, finish_job
from apps.operations.services.labs import LabActionRefused, start_blocker, start_lab

CONTRACT = Path(settings.BASE_DIR) / "tests" / "contract" / "read-topology.json"
TOPO_FILE = "/opt/lab/topology.clab.yml"
CEOS = "registry.arolo-solutions.com/netos/ceos:4.35.3F"
CEOS_LAYERS = ["sha256:l1", "sha256:l2"]


def recorded_result() -> dict:
    """Return the ``lab.read_topology`` result of the contract scenario."""
    scenario = json.loads(CONTRACT.read_text())
    for step in scenario["steps"]:
        request = step.get("request") or {}
        if request.get("path", "").endswith("/result"):
            return request["body"]["result"]
    raise AssertionError("no result in read-topology.json")


def fake_diff_ids(image) -> list[str]:
    """Layers of the library images: only the cEOS one has some (its archive in real life)."""
    return CEOS_LAYERS if image.reference == CEOS else []


def run_read(operation: Operation, result: dict | None = None, error: str = "") -> Job:
    """Answer the read job of ``operation`` as the daemon does."""
    job = operation.jobs.get()
    claim_job(job.host, job.pk)
    status = Job.Status.FAILED if error else Job.Status.SUCCEEDED
    return finish_job(job.host, job.pk, status, result or {}, error)


@mock.patch("apps.hosts.services.manage.diff_ids", fake_diff_ids)
@mock.patch("apps.daemonapi.services.host_images.diff_ids", fake_diff_ids)
class ManageTests(TestCase):
    """The Manage dialog and the lab it creates."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Host clab-multivendor with multivendor (r1, r2) and multivendor-r4 grouped in it."""
        cls.admin = make_user("admin")
        cls.lab_user = make_user("lu", Role.LAB_USER)
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.host = make_host("clab-multivendor", mgmt_pool="172.22.0.0/16")
        enroll(cls.host)
        cls.host.inventory_images = [
            {"reference": "ceos:4.35.3F", "id": "sha256:2c9d4e1f0a7b", "layers": CEOS_LAYERS},
            {"reference": CEOS, "id": "sha256:2c9d4e1f0a7b", "layers": CEOS_LAYERS},
        ]
        cls.host.save()
        make_image("ghcr.io/nokia/srlinux", "24.10.1", image_id="sha256:6b1f0c8e7a2d")
        make_image("registry.arolo-solutions.com/netos/ceos", "4.35.3F", image_id="sha256:other")
        make_template()
        make_template(
            "Arista cEOS",
            kind=Template.Kind.ARISTA_CEOS,
            default_image=CEOS,
            vendor="Arista",
            if_pattern="eth{n}",
        )
        now = timezone.now()
        cls.multivendor = UnmanagedLab.objects.create(
            host=cls.host,
            name="multivendor",
            nodes=[
                {"name": "r1-srl", "container": "clab-multivendor-r1-srl", "state": "running"},
                {"name": "r2-ceos", "container": "clab-multivendor-r2-ceos", "state": "running"},
            ],
            network="clab-devmgmt",
            subnet="172.31.0.0/24",
            topology_file=TOPO_FILE,
            topology_nodes=["r1-srl", "r2-ceos", "r4-xe"],
            seen_at=now,
        )
        cls.r4 = UnmanagedLab.objects.create(
            host=cls.host,
            name="multivendor-r4",
            nodes=[{"name": "r4-xe", "container": "clab-multivendor-r4-r4-xe", "state": "running"}],
            network="clab-devmgmt",
            subnet="172.31.0.0/24",
            topology_file="/opt/lab/labs/r4-xe/r4-xe.clab.yml",
            topology_nodes=["r4-xe"],
            grouped_in=cls.multivendor,
            seen_at=now,
        )
        cls.url = f"/hosts/{cls.host.pk}/unmanaged/multivendor/manage"

    def setUp(self) -> None:
        """Sign in as the lab user (the users who create labs may Manage)."""
        self.client.force_login(self.lab_user)

    def drop_c8000v(self) -> None:
        """No enabled template for the kind of r4-xe."""
        Template.objects.filter(kind=Template.Kind.CISCO_C8000V).update(enabled=False)

    def make_c8000v(self) -> Template:
        """The template of r4-xe."""
        return make_template(
            "Cisco C8000V test",
            kind=Template.Kind.CISCO_C8000V,
            default_image="vrnetlab/cisco_c8000v:17.15.01a",
            vendor="Cisco",
            if_pattern="Gi{n}",
        )

    def read(self, result: dict | None = None, error: str = "") -> Operation:
        """Open the dialog (queues the read) and answer the job."""
        response = self.client.get(self.url, **HTMX)
        self.assertEqual(response.status_code, 200)
        operation = Operation.objects.get(kind=Operation.Kind.UNMANAGED_READ)
        run_read(operation, recorded_result() if result is None and not error else result, error)
        return operation

    def post(self, operation: Operation, **fields) -> object:
        """POST the dialog with the proposed values, changed by ``fields``."""
        data = {
            "operation": operation.pk,
            "subnet": "172.22.0.0/24",
            "name": "multivendor",
            "addr_r1-srl": "172.22.0.20",
            "addr_r2-ceos": "172.22.0.21",
            "addr_r4-xe": "172.22.0.23",
        }
        data.update(fields)
        return self.client.post(self.url, data, **HTMX)

    def test_roles(self) -> None:
        """A viewer gets 403; opened directly, the dialog goes back to the Unmanaged tab."""
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(self.url, **HTMX).status_code, 403)
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertRedirects(response, f"/hosts/{self.host.pk}/?tab=unmanaged")
        self.assertFalse(Operation.objects.exists())

    def test_grouped_lab_has_no_dialog(self) -> None:
        """A lab grouped in another one is managed through it: 404 on its own URL."""
        url = f"/hosts/{self.host.pk}/unmanaged/multivendor-r4/manage"
        self.assertEqual(self.client.get(url, **HTMX).status_code, 404)

    def test_reading_then_proposal(self) -> None:
        """The read is queued with the group, polled, then the proposal is shown."""
        self.drop_c8000v()
        response = self.client.get(self.url, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.UNMANAGED_READ)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.LAB_READ_TOPOLOGY)
        self.assertEqual(job.payload, {"lab": "multivendor", "also": ["multivendor-r4"]})
        self.assertContains(response, 'data-state="reading"')
        self.assertContains(response, f"?operation={operation.pk}")
        self.assertContains(response, 'hx-trigger="every 2s"')
        # Opened again while it runs: the same read.
        self.client.get(self.url, **HTMX)
        self.assertEqual(Operation.objects.count(), 1)
        poll = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(poll, 'data-state="reading"')

        run_read(operation, recorded_result())
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        proposal = response.context["proposal"]
        rows = {row.name: row for row in proposal.nodes}
        self.assertEqual(str(proposal.subnet), "172.22.0.0/24")
        self.assertEqual(rows["r1-srl"].library.reference, "ghcr.io/nokia/srlinux:24.10.1")
        self.assertEqual(rows["r2-ceos"].library.reference, CEOS)
        self.assertIsNone(rows["r4-xe"].library)
        self.assertEqual(rows["r4-xe"].lab, "multivendor-r4")
        self.assertEqual(
            {name: row.proposed for name, row in rows.items()},
            {"r1-srl": "172.22.0.20", "r2-ceos": "172.22.0.21", "r4-xe": ""},
        )
        self.assertEqual(rows["r1-srl"].old_in_config, ["172.31.0.20"])
        self.assertEqual(rows["r2-ceos"].old_in_config, ["172.31.0.21"])
        self.assertTrue(rows["r4-xe"].refused)
        self.assertFalse(proposal.can_manage)
        self.assertContains(response, "1 node cannot be imported")
        self.assertContains(response, "r4-xe uses the kind cisco_c8000v")
        self.assertContains(response, 'value="172.22.0.20"')
        self.assertContains(response, "Startup configurations with an old management address")
        self.assertContains(response, "containerlab destroy -t /opt/lab/topology.clab.yml")
        self.assertContains(response, "containerlab destroy -t /opt/lab/labs/r4-xe/r4-xe.clab.yml")
        self.assertContains(response, "startup-config: not kept for r4-xe")

    def test_failed_read(self) -> None:
        """A failed job shows its error and Read again."""
        operation = self.read(error="lab not found on the host: no container of lab multivendor")
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(response, "The lab cannot be read on the host")
        self.assertContains(response, "no container of lab multivendor")
        self.assertContains(response, "Read again")

    def test_manage_creates_the_lab(self) -> None:
        """The draft lab: subnet reserved, addresses, library images, versions, Managed as."""
        self.make_c8000v()
        operation = self.read()
        response = self.post(operation, **{"addr_r4-xe": ""})
        lab = Lab.objects.get(name="multivendor", host=self.host)
        self.assertEqual(response.headers["HX-Redirect"], f"/labs/{lab.pk}/")
        self.assertEqual(lab.state, Lab.State.DRAFT)
        self.assertEqual(lab.owner, self.lab_user)
        self.assertEqual(lab.mgmt_subnet, "172.22.0.0/24")
        nodes = {node.name: node for node in lab.nodes.all()}
        self.assertEqual(nodes["r1-srl"].mgmt_mode, Node.MgmtMode.FIXED)
        self.assertEqual(nodes["r1-srl"].mgmt_ipv4, "172.22.0.20")
        self.assertEqual(nodes["r4-xe"].mgmt_mode, Node.MgmtMode.AUTO)
        self.assertIsNone(nodes["r4-xe"].mgmt_ipv4)
        self.assertEqual(nodes["r1-srl"].image_reference, "ghcr.io/nokia/srlinux:24.10.1")
        self.assertEqual(nodes["r2-ceos"].image_reference, CEOS)
        self.assertEqual(nodes["r4-xe"].image_reference, "vrnetlab/cisco_c8000v:17.15.01a")
        self.assertEqual(lab.links.count(), 2)
        config = NodeConfig.objects.get(node=nodes["r1-srl"])
        self.assertEqual((config.version, config.origin), (1, NodeConfig.Origin.HOST))
        self.assertIn("172.31.0.20/24", config.content)
        self.assertEqual(config.created_by, self.lab_user)
        self.assertFalse(NodeConfig.objects.filter(node=nodes["r4-xe"]).exists())
        self.assertEqual(set(UnmanagedLab.objects.values_list("managed_as", flat=True)), {lab.pk})

        # The tab says so, the dialog too, and the lab page has its callout.
        self.client.force_login(self.admin)
        tab = self.client.get(f"/hosts/{self.host.pk}/", {"tab": "unmanaged"})
        self.assertContains(tab, "Managed as")
        self.assertNotContains(tab, 'data-action="manage"')
        self.assertContains(self.client.get(self.url, **HTMX), "Already managed as multivendor")
        page = self.client.get(f"/labs/{lab.pk}/")
        self.assertContains(page, "The lab started by hand still runs on the host")
        self.assertContains(page, "The start is refused until then")

        # Same name as a lab started by hand that still runs: no start.
        self.assertIn("A lab started by hand with the same name", start_blocker(lab))
        with self.assertRaisesMessage(LabActionRefused, "would remove its containers"):
            start_lab(lab, self.admin)

        # Once the lab started by hand is gone, the inventory drops the rows.
        receive_inventory(
            self.host, {"images": [], "labs": [], "containers": [], "volumes": [], "ports": []}
        )
        self.assertNotIn("same name", start_blocker(lab))
        self.assertNotContains(self.client.get(f"/labs/{lab.pk}/"), "hand-run-callout")

    def test_host_ports_kept_or_changed(self) -> None:
        """The dialog shows the kept and the changed host ports; Manage creates the rules."""
        self.make_c8000v()
        result = recorded_result()
        result["topology"] = result["topology"].replace(
            "    r2-ceos:",
            "      ports:\n        - 20013:4030/tcp\n        - 8443:4031\n    r2-ceos:",
            1,
        )
        operation = self.read(result)
        page = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(page, "20013/tcp</span> kept")
        self.assertContains(page, "8443/tcp</span> changed")
        self.assertContains(page, "Outside the range 20000-29999 of the host: NetStudio picks")
        self.assertContains(page, "ports: host ports not kept on r1-srl")
        self.post(operation, **{"addr_r4-xe": ""})
        lab = Lab.objects.get(name="multivendor", host=self.host)
        rules = {r.node_port: r.host_port for r in lab.port_forwards.filter(node__name="r1-srl")}
        self.assertEqual(rules[4030], 20013)
        self.assertNotEqual(rules[4031], 8443)

    def test_vendor_interface_names(self) -> None:
        """The C8000V template names eth{n}: Gi2 of the file is eth1, the container interface
        containerlab made for it; the dialog says so."""
        template = self.make_c8000v()
        Template.objects.filter(pk=template.pk).update(if_pattern="eth{n}")
        operation = self.read()
        page = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(page, "links: interface names translated on r4-xe")
        self.assertContains(page, "r4-xe: Gi2 imported as eth1.")
        self.post(operation, **{"addr_r4-xe": ""})
        lab = Lab.objects.get(name="multivendor", host=self.host)
        link = lab.links.get(b_node__name="r4-xe")
        self.assertEqual((link.a_interface, link.b_interface), ("eth2", "eth1"))

    def test_node_files(self) -> None:
        """A bind of a file next to the topology becomes a node file."""
        self.make_c8000v()
        operation = self.read()
        self.post(operation)
        lab = Lab.objects.get(name="multivendor", host=self.host)
        row = NodeFile.objects.get(node__lab=lab)
        self.assertEqual((row.node.name, row.name), ("r2-ceos", "EosIntfMapping.json"))
        self.assertEqual(row.path, "/mnt/flash/EosIntfMapping.json")
        self.assertTrue(row.read_only)
        self.assertIn(b"Ethernet1/1", bytes(row.content))
        proposal = build_proposal(self.multivendor, read_result(operation)[0])
        warning = next(
            n for n in proposal.result.warnings if n.title == "license: not imported on r4-xe"
        )
        self.assertIn("outside the folder", warning.detail)
        # The dialog names what the copy keeps beyond the startup configuration.
        r2 = next(row for row in proposal.nodes if row.name == "r2-ceos")
        self.assertIn("file /mnt/flash/EosIntfMapping.json", r2.kept)

    def test_images_missing_from_the_library_say_what_to_do(self) -> None:
        """An image the file names and the library lacks gets a way to add it: pull it when its
        registry is declared, else declare the registry first (Pull then opens on it)."""
        from apps.catalog.models import Registry

        self.make_c8000v()
        operation = self.read()
        proposal = build_proposal(self.multivendor, read_result(operation)[0])
        (todo,) = proposal.images_to_add
        self.assertEqual(todo["reference"], "vrnetlab/cisco_c8000v:17.15.01a")
        self.assertEqual((todo["path"], todo["tag"]), ("vrnetlab/cisco_c8000v", "17.15.01a"))
        self.assertEqual(todo["nodes"], ["r4-xe"])
        self.assertEqual(todo["registry"], Registry.objects.get(url="registry-1.docker.io"))
        response = self.post(operation, **{"addr_r1-srl": "x"})
        self.assertContains(response, 'id="manage-images-to-add"', status_code=422)
        # Listed once: the import warning on the images pulled at the start is left out.
        self.assertNotContains(response, "Images pulled at the start", status_code=422)
        self.assertContains(response, 'data-action="pull-missing-image"', status_code=422)
        self.assertContains(response, "repository=vrnetlab/cisco_c8000v", status_code=422)
        # The registry of the image is not declared: Add the registry, then Pull.
        Registry.objects.all().delete()
        response = self.post(operation, **{"addr_r1-srl": "x"})
        self.assertContains(response, 'data-action="add-registry"', status_code=422)
        self.assertContains(response, "registries/new?url=registry-1.docker.io", status_code=422)
        self.assertNotContains(response, 'data-action="pull-missing-image"', status_code=422)

    def test_refused_fields(self) -> None:
        """Name taken, addresses outside the subnet, the gateway or twice: 422, nothing made."""
        self.make_c8000v()
        make_lab(self.admin, self.host, "multivendor")
        operation = self.read()
        response = self.post(
            operation,
            **{"addr_r1-srl": "172.31.0.20", "addr_r2-ceos": "172.22.0.1", "addr_r4-xe": "x"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "already has this name", status_code=422)
        self.assertContains(response, "is not in the lab subnet 172.22.0.0/24", status_code=422)
        self.assertContains(response, "is the gateway", status_code=422)
        self.assertContains(response, "x is not an IPv4 address", status_code=422)
        response = self.post(
            operation,
            name="mv",
            **{"addr_r1-srl": "172.22.0.30", "addr_r2-ceos": "172.22.0.30"},
        )
        self.assertContains(response, "is already given to r1-srl", status_code=422)
        self.assertEqual(Lab.objects.count(), 1)

    def test_kind_without_template(self) -> None:
        """r4-xe has no template: the import error is shown and Manage refused."""
        self.drop_c8000v()
        operation = self.read()
        response = self.post(operation)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(Lab.objects.exists())

    def test_subnet_taken_meanwhile(self) -> None:
        """Another lab took the proposed subnet: 422 with the new proposal."""
        self.make_c8000v()
        operation = self.read()
        make_lab(self.admin, self.host, "other", mgmt_subnet="172.22.0.0/24")
        response = self.post(operation)
        self.assertContains(response, "was given to another lab meanwhile", status_code=422)
        self.assertContains(response, 'value="172.22.1.20"', status_code=422)
        self.assertFalse(Lab.objects.filter(name="multivendor").exists())

    def restart(self, operation: Operation, **fields):
        """POST "Manage and restart" with the confirmation, changed by ``fields``."""
        self.make_c8000v()
        make_image("vrnetlab/cisco_c8000v", "17.15.01a", image_id="sha256:c8000v")
        data = {"action": "restart", "confirm_destroy": "yes", "addr_r4-xe": ""}
        data.update(fields)
        return self.post(operation, **data)

    def answer_destroy(self, error: str = "", result: dict | None = None) -> Operation:
        """Answer the destroy job of the operation of the new lab as the daemon does."""
        destroy = Operation.objects.get(kind=Operation.Kind.UNMANAGED_DESTROY)
        job = destroy.jobs.get()
        claim_job(job.host, job.pk)
        status = Job.Status.FAILED if error else Job.Status.SUCCEEDED
        finish_job(job.host, job.pk, status, result or {"ok": True, "leftovers": []}, error)
        destroy.refresh_from_db()
        return destroy

    def test_manage_and_restart_needs_the_confirmation(self) -> None:
        """No box ticked: the dialog comes back (422), no lab, no destroy job."""
        operation = self.read()
        response = self.restart(operation, confirm_destroy="")
        self.assertContains(response, "Tick the box to confirm", status_code=422)
        self.assertFalse(Lab.objects.filter(host=self.host).exists())
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.UNMANAGED_DESTROY).exists())
        self.assertFalse(Job.objects.filter(type=Job.Type.LAB_DESTROY_UNMANAGED).exists())
        self.assertFalse(UnmanagedLab.objects.filter(managed_as__isnull=False).exists())

    def test_plain_manage_never_destroys(self) -> None:
        """The Manage button (and a post with no action) only creates the draft lab."""
        operation = self.read()
        self.make_c8000v()
        self.post(operation, confirm_destroy="yes", action="manage", **{"addr_r4-xe": ""})
        self.assertTrue(Lab.objects.filter(name="multivendor").exists())
        self.assertFalse(Job.objects.filter(type=Job.Type.LAB_DESTROY_UNMANAGED).exists())

    def test_dialog_offers_both_paths(self) -> None:
        """The callout names the two ways, the buttons are there, the box is not ticked."""
        operation = self.read()
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(response, "Stop the old lab before the first start")
        self.assertContains(response, "Manage and restart stops the lab started by hand")
        self.assertContains(response, 'name="action" value="restart"')
        self.assertContains(response, "Its named volumes are kept")
        self.assertNotContains(response, "checked")

    @mock.patch("apps.operations.services.labs.unsendable_images", return_value="")
    def test_manage_and_restart_destroys_then_starts(self, _unsendable) -> None:
        """The lab is created, the destroy queued by topology file; the start follows."""
        operation = self.read()
        response = self.restart(operation)
        lab = Lab.objects.get(name="multivendor", host=self.host)
        self.assertEqual(response.headers["HX-Redirect"], f"/labs/{lab.pk}/")
        self.assertEqual(lab.state, Lab.State.DRAFT)
        destroy = Operation.objects.get(kind=Operation.Kind.UNMANAGED_DESTROY)
        self.assertEqual((destroy.lab, destroy.user, destroy.host), (lab, self.lab_user, self.host))
        job = destroy.jobs.get()
        self.assertEqual(job.type, Job.Type.LAB_DESTROY_UNMANAGED)
        self.assertEqual(
            job.payload,
            {"lab": "multivendor", "also": ["multivendor-r4"], "topology_file": TOPO_FILE},
        )
        # Nothing started yet, the lab started by hand is still listed.
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_START).exists())
        self.assertEqual(UnmanagedLab.objects.count(), 2)

        destroy = self.answer_destroy()
        self.assertEqual(destroy.status, Operation.Status.SUCCEEDED)
        self.assertFalse(UnmanagedLab.objects.exists())
        start = Operation.objects.get(kind=Operation.Kind.LAB_START)
        self.assertEqual((start.lab, start.user), (lab, self.lab_user))
        lab.refresh_from_db()
        self.assertEqual(lab.state, Lab.State.DEPLOYING)
        self.assertIn(f"Starting multivendor (operation {start.pk})", destroy.log)

    def test_failed_destroy_leaves_the_draft(self) -> None:
        """A failed destroy: the lab stays a draft, nothing starts, the log says why."""
        operation = self.read()
        self.restart(operation)
        destroy = self.answer_destroy(
            error="container clab-multivendor-r1-srl carries a NetStudio label"
        )
        self.assertEqual(destroy.status, Operation.Status.FAILED)
        lab = Lab.objects.get(name="multivendor", host=self.host)
        self.assertEqual(lab.state, Lab.State.DRAFT)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_START).exists())
        self.assertEqual(UnmanagedLab.objects.count(), 2)
        self.assertIn("carries a NetStudio label", destroy.log)
        self.assertIn("stays a draft and is not started", destroy.log)
        self.assertIn("carries a NetStudio label", destroy.summary)

    def test_destroyed_but_start_refused(self) -> None:
        """A start that the usual checks refuse is told in the log; the lab stays a draft."""
        operation = self.read()
        self.restart(operation)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        destroy = self.answer_destroy()
        self.assertEqual(destroy.status, Operation.Status.SUCCEEDED)
        self.assertIn("did not start", destroy.log)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_START).exists())

    def test_manage_and_restart_host_not_online(self) -> None:
        """An offline daemon cannot destroy: nothing is created."""
        operation = self.read()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        response = self.restart(operation)
        self.assertContains(response, "cannot be stopped now", status_code=422)
        self.assertFalse(Lab.objects.filter(host=self.host).exists())
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.UNMANAGED_DESTROY).exists())

    def test_manage_and_restart_roles(self) -> None:
        """A viewer cannot post it."""
        operation = self.read()
        self.client.force_login(self.viewer)
        self.assertEqual(self.restart(operation).status_code, 403)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.UNMANAGED_DESTROY).exists())

    def test_closed_host(self) -> None:
        """A host in maintenance takes no new lab."""
        self.host.maintenance = True
        self.host.save()
        self.host.refresh_status()
        response = self.client.get(self.url, **HTMX)
        self.assertContains(response, "no lab is created there")
        self.assertFalse(Operation.objects.exists())

    def test_library_image(self) -> None:
        """By config digest, by the inventory of the host, by layers; None otherwise."""
        self.assertEqual(
            library_image(self.host, "sha256:6b1f0c8e7a2d").reference,
            "ghcr.io/nokia/srlinux:24.10.1",
        )
        self.assertEqual(library_image(self.host, "sha256:2c9d4e1f0a7b").reference, CEOS)
        self.host.inventory_images = [
            {"reference": "ceos:4.35.3F", "id": "sha256:2c9d4e1f0a7b", "layers": CEOS_LAYERS}
        ]
        self.assertEqual(library_image(self.host, "sha256:2c9d4e1f0a7b").reference, CEOS)
        self.assertIsNone(library_image(self.host, "sha256:unknown"))
        self.assertIsNone(library_image(self.host, ""))

    def test_read_result_unreadable(self) -> None:
        """A result without the topology fails the read with the reason."""
        operation = self.read(result={"configs": {}})
        topology, error = read_result(operation)
        self.assertIsNone(topology)
        self.assertIn("'topology_file' is required", error)

    def test_template_without_extraction(self) -> None:
        """A router whose template does not extract (XRd) keeps its file as version 1."""
        self.make_c8000v()
        Template.objects.filter(kind=Template.Kind.ARISTA_CEOS).update(config_extraction=False)
        operation = self.read()
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        rows = {row.name: row for row in response.context["proposal"].nodes}
        self.assertTrue(rows["r2-ceos"].has_config)
        self.assertEqual(rows["r2-ceos"].config_error, "")
        self.assertNotContains(response, "startup-config: not kept for r2-ceos")
        self.post(operation)
        lab = Lab.objects.get(name="multivendor")
        configs = NodeConfig.objects.filter(node__lab=lab)
        self.assertEqual(
            sorted(configs.values_list("node__name", "version", "origin")),
            [("r1-srl", 1, "host"), ("r2-ceos", 1, "host")],
        )

    def test_app_keeps_no_configuration(self) -> None:
        """A startup-config on a node of an app template is "not kept"."""
        self.make_c8000v()
        Template.objects.filter(kind=Template.Kind.ARISTA_CEOS).update(
            category=Template.Category.APP, config_extraction=False
        )
        operation = self.read()
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        rows = {row.name: row for row in response.context["proposal"].nodes}
        self.assertFalse(rows["r2-ceos"].has_config)
        self.assertIn("apps keep no saved configuration", rows["r2-ceos"].config_error)
        self.assertContains(response, "startup-config: not kept for r2-ceos")

    def test_left_out_nodes(self) -> None:
        """A container whose node is in no topology file of the group is listed, left out."""
        self.r4.nodes = [*self.r4.nodes, {"name": "extra", "container": "c", "state": "running"}]
        self.r4.save()
        topology = read_host_topology(recorded_result())
        proposal = build_proposal(self.multivendor, topology)
        self.assertEqual(proposal.left_out, [("extra", "multivendor-r4")])

    def keep_subnet(self) -> None:
        """The subnet of the labs started by hand, 172.31.0.0/24, is in the host pool."""
        Host.objects.filter(pk=self.host.pk).update(mgmt_pool="172.31.0.0/16")

    def post_kept(self, operation: Operation, **fields):
        """POST the dialog with the addresses of today."""
        data = {
            "subnet": "172.31.0.0/24",
            "addr_r1-srl": "172.31.0.20",
            "addr_r2-ceos": "172.31.0.21",
            "addr_r4-xe": "",
        }
        data.update(fields)
        return self.post(operation, **data)

    def test_subnet_of_the_lab_started_by_hand_kept(self) -> None:
        """In the pool and used by the group only: the nodes keep their addresses, and their
        configurations hold no old address."""
        self.keep_subnet()
        self.make_c8000v()
        operation = self.read()
        response = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        proposal = response.context["proposal"]
        rows = {row.name: row for row in proposal.nodes}
        self.assertEqual(str(proposal.subnet), "172.31.0.0/24")
        self.assertTrue(proposal.keeps_subnet)
        self.assertEqual(rows["r1-srl"].proposed, "172.31.0.20")
        self.assertEqual(rows["r1-srl"].old_in_config, [])
        self.assertContains(response, 'id="manage-subnet-kept"')
        self.assertNotContains(response, "Startup configurations with an old management address")

        self.post_kept(operation)
        lab = Lab.objects.get(name="multivendor", host=self.host)
        self.assertEqual(lab.mgmt_subnet, "172.31.0.0/24")
        self.assertEqual(lab.nodes.get(name="r1-srl").mgmt_ipv4, "172.31.0.20")

    def test_kept_subnet_waits_for_the_lab_started_by_hand(self) -> None:
        """Plain Manage under another name: the start is refused while the lab started by hand
        still uses the subnet."""
        self.keep_subnet()
        self.make_c8000v()
        operation = self.read()
        self.post_kept(operation, name="mv-new")
        lab = Lab.objects.get(name="mv-new", host=self.host)
        self.assertIn("still uses the subnet 172.31.0.0/24", start_blocker(lab, self.lab_user))
        with self.assertRaisesMessage(LabActionRefused, "still uses the subnet"):
            start_lab(lab, self.lab_user)

    @mock.patch("apps.operations.services.labs.unsendable_images", return_value="")
    def test_kept_subnet_with_manage_and_restart(self, _unsendable) -> None:
        """Manage and restart: the lab started by hand is destroyed, the new lab starts on its
        subnet."""
        self.keep_subnet()
        operation = self.read()
        self.restart(
            operation,
            subnet="172.31.0.0/24",
            **{"addr_r1-srl": "172.31.0.20"},
            **{"addr_r2-ceos": "172.31.0.21"},
        )
        self.answer_destroy()
        lab = Lab.objects.get(name="multivendor", host=self.host)
        self.assertEqual(lab.mgmt_subnet, "172.31.0.0/24")
        self.assertEqual(lab.state, Lab.State.DEPLOYING)


class ReadHostTopologyTests(TestCase):
    """The reader of the ``lab.read_topology`` result."""

    def test_recorded_result(self) -> None:
        """The contract result reads as is."""
        topology = read_host_topology(recorded_result())
        self.assertEqual(topology.topology_file, TOPO_FILE)
        self.assertEqual(sorted(topology.configs), ["r1-srl", "r2-ceos"])
        self.assertEqual(topology.addresses["r4-xe"], "172.31.0.23")
        self.assertIn(b"EthernetIntf", topology.files["EosIntfMapping.json"])
        self.assertIn("outside the folder", topology.file_errors["../../etc/shadow"])

    def test_bad_results(self) -> None:
        """Missing topology, values that are not strings."""
        good = recorded_result()
        for bad in (
            {},
            {**good, "topology": ""},
            {**good, "configs": []},
            {**good, "images": {"r1": 3}},
            {**good, "files": {"a": "not base64!"}},
        ):
            with self.subTest(bad=bad), self.assertRaises(BadPayload):
                read_host_topology(bad)


class GroupingTests(TestCase):
    """The inventory groups the labs started by hand."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An online host."""
        cls.host = make_host("clab-multivendor")
        enroll(cls.host)
        cls.admin = make_user("admin")

    def inventory(self) -> dict:
        """The five labs of the owner's host, as the daemon reports them."""
        labs = {
            "multivendor": (
                ["r1-srl", "r2-ceos", "r3-xrd"],
                "/opt/lab/topology.clab.yml",
                ["r1-srl", "r2-ceos", "r3-xrd", "r4-xe", "r5-nx"],
            ),
            "multivendor-r4": (["r4-xe"], "/opt/lab/labs/r4-xe/r4-xe.clab.yml", ["r4-xe"]),
            "multivendor-r5": (["r5-nx"], "/opt/lab/labs/r5-nx/r5-nx.clab.yml", ["r5-nx"]),
            "firewalls": (
                ["fw-fgt"],
                "/opt/lab/labs/firewalls/firewalls.clab.yml",
                ["fw-fgt", "fw-pan"],
            ),
            "firewalls-pan": (["fw-pan"], "/opt/lab/labs/firewalls/fw-pan.clab.yml", ["fw-pan"]),
        }
        return {
            "images": [],
            "labs": [
                {
                    "name": name,
                    "netstudio_lab_id": None,
                    "nodes": nodes,
                    "network": "clab-devmgmt",
                    "subnet": "172.31.0.0/24",
                    "topology_file": topo,
                    "topology_nodes": declared,
                }
                for name, (nodes, topo, declared) in labs.items()
            ],
            "containers": [
                {
                    "id": f"c-{node}",
                    "name": f"clab-{name}-{node}",
                    "state": "running",
                    "lab": name,
                    "node": node,
                    "kind": "linux",
                    "image_id": f"sha256:{node}",
                    "topology_file": topo,
                }
                for name, (nodes, topo, _) in labs.items()
                for node in nodes
            ],
            "volumes": [],
            "ports": [],
        }

    def test_grouped_rows(self) -> None:
        """multivendor takes r4 and r5, firewalls takes firewalls-pan; one row each."""
        receive_inventory(self.host, self.inventory())
        heads = dict(UnmanagedLab.objects.values_list("name", "grouped_in__name").order_by("name"))
        self.assertEqual(
            heads,
            {
                "firewalls": None,
                "firewalls-pan": "firewalls",
                "multivendor": None,
                "multivendor-r4": "multivendor",
                "multivendor-r5": "multivendor",
            },
        )
        r1 = UnmanagedLab.objects.get(name="multivendor").nodes[0]
        self.assertEqual(
            r1,
            {
                "name": "r1-srl",
                "container": "clab-multivendor-r1-srl",
                "state": "running",
                "kind": "linux",
                "image_id": "sha256:r1-srl",
            },
        )
        self.client.force_login(self.admin)
        page = self.client.get(f"/hosts/{self.host.pk}/", {"tab": "unmanaged"})
        self.assertContains(
            page, 'Unmanaged <span class="cnt" id="host-unmanaged-count">2</span>', html=False
        )
        self.assertContains(
            page, 'also r4-xe from <span class="ns-mono">multivendor-r4</span>, r5-nx from'
        )
        self.assertContains(page, 'data-action="manage"', count=2)

        # The topology file of multivendor cannot be read any more: no group.
        inventory = self.inventory()
        inventory["labs"][0]["topology_nodes"] = []
        receive_inventory(self.host, inventory)
        self.assertFalse(
            UnmanagedLab.objects.filter(name__startswith="multivendor-", grouped_in__isnull=False)
        )
