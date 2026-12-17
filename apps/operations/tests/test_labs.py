"""Lab lifecycle services and the handlers of the lab jobs."""

import base64
import json
from pathlib import Path

import yaml
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.models import Image
from apps.hosts.models import Host, HostExternalNetwork, HostImage, UnmanagedLab
from apps.hosts.tests.helpers import enroll
from apps.labs.models import Lab, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services import forwards
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import (
    load_images,
    load_topology,
    make_templates,
    two_routers,
)
from apps.operations.models import Job, Operation
from apps.operations.services import (
    ImageTransferRefused,
    LabActionRefused,
    LabBusy,
    cancel_after_extraction,
    check_remove,
    claim_job,
    delete_lab,
    force_stop_lab,
    go_on_without_configs,
    pause_lab,
    restart_node,
    resume_lab,
    start_blocker,
    start_lab,
    stop_lab,
    stop_node,
)
from apps.operations.services.deploy_files import daemon_payload
from apps.operations.services.labs import deployed_name

RUNNING = "running"


def run_job(job: Job, result: dict | None = None, error: str = "") -> Job:
    """Claim ``job`` as its daemon and post its result: failed when ``error`` is given."""
    from apps.operations.services import finish_job

    claim_job(job.host, job.pk)
    status = Job.Status.FAILED if error else Job.Status.SUCCEEDED
    return finish_job(job.host, job.pk, status, result or {}, error)


def nodes_result(lab: Lab, state: str = RUNNING, **states: str) -> dict:
    """Return a ``nodes`` result with every node of ``lab`` in ``state`` (or ``states``)."""
    return {
        "nodes": [
            {
                "name": node.name,
                "state": states.get(node.name, state),
                "container_id": f"c-{node.name}",
            }
            for node in lab.nodes.order_by("name")
        ]
    }


def files_of(payload: dict) -> dict[str, str]:
    """Return the startup files of a ``lab.deploy`` payload: path and decoded content."""
    return {item["path"]: base64.b64decode(item["content"]).decode() for item in payload["files"]}


def job_of(operation: Operation, job_type: str) -> Job:
    """Return the job of ``job_type`` of ``operation``."""
    return operation.jobs.get(type=job_type)


@override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.com/")
class LabTestCase(TestCase):
    """An online host, templates with their images on the host, a lab user and a two-router lab."""

    def setUp(self) -> None:
        """Create the data; the lab holds two linked routers, saved through the studio."""
        self.host = make_host()
        enroll(self.host)
        self.host.refresh_from_db()
        self.templates = make_templates()
        load_images(self.host)
        self.user = make_user("alice")
        self.lab = make_lab(self.user, self.host)
        save_topology(self.lab, two_routers(), self.user, None)
        self.lab.refresh_from_db()

    def start(self) -> Operation:
        """Start the lab and return the operation."""
        return start_lab(self.lab, self.user)

    def run_start(self, **states: str) -> Operation:
        """Start the lab and answer every job; ``states`` gives node states of the inspect."""
        operation = self.start()
        for job in operation.jobs.order_by("sequence"):
            result = nodes_result(self.lab, **states) if job.type.startswith("lab.") else {}
            if job.type == Job.Type.IMAGES_ENSURE:
                result = {"images": []}
            run_job(job, result)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        return operation


class StartTests(LabTestCase):
    """``start_lab``: checks, allocations and jobs."""

    def test_jobs_and_state(self) -> None:
        """The lab deploys: images, deploy, inspect; subnet and addresses allocated."""
        operation = self.start()
        self.lab.refresh_from_db()
        self.assertEqual(operation.kind, Operation.Kind.LAB_START)
        self.assertEqual(operation.lab, self.lab)
        self.assertEqual(operation.host, self.host)
        self.assertEqual(
            list(operation.jobs.values_list("type", flat=True)),
            [Job.Type.IMAGES_ENSURE, Job.Type.LAB_DEPLOY, Job.Type.LAB_INSPECT],
        )
        self.assertEqual(self.lab.state, Lab.State.DEPLOYING)
        self.assertEqual(self.lab.started_by, self.user)
        self.assertIsNotNone(self.lab.last_started_at)
        self.assertEqual(self.lab.mgmt_subnet, "172.20.0.0/24")
        addresses = dict(self.lab.nodes.values_list("name", "mgmt_ipv4"))
        self.assertEqual(addresses, {"leaf1": "172.20.0.11", "spine1": "172.20.0.12"})
        operation.refresh_from_db()
        self.assertIn("asked by alice", operation.log)

    def test_deploy_payload(self) -> None:
        """``lab.deploy`` carries the YAML, the outbound choice, the files and volumes."""
        node = self.lab.nodes.get(name="spine1")
        node.template.startup_config = "set / system name host-name spine1\n"
        node.template.save()
        PortForward.objects.create(
            lab=self.lab, node=node, node_port=22, host_port=20022, description="SSH"
        )
        payload = job_of(self.start(), Job.Type.LAB_DEPLOY).payload
        self.assertEqual(payload["lab_id"], self.lab.pk)
        self.assertEqual(payload["name"], "dc-fabric")
        self.assertEqual(payload["network"], {"outbound": True})
        self.assertNotIn("ports", payload)
        self.assertEqual(payload["volumes"], [])
        document = yaml.safe_load(payload["yaml"])
        spine = document["topology"]["nodes"]["spine1"]
        self.assertEqual(spine["mgmt-ipv4"], "172.20.0.12")
        self.assertEqual(spine["startup-config"], "configs/spine1.cfg")
        self.assertEqual(spine["ports"], ["20022:22/tcp"])
        self.assertEqual(
            document["mgmt"],
            {
                "network": "lab-dc-fabric",
                "ipv4-subnet": "172.20.0.0/24",
                "ipv4-gw": "172.20.0.1",
                "external-access": False,
            },
        )
        files = files_of(payload)
        self.assertEqual(
            files,
            {
                "configs/leaf1.cfg": node.template.startup_config,
                "configs/spine1.cfg": node.template.startup_config,
            },
        )

    def test_startup_choice(self) -> None:
        """The latest saved version, a chosen version, or the template default."""
        spine = self.lab.nodes.get(name="spine1")
        leaf = self.lab.nodes.get(name="leaf1")
        for version in (1, 2):
            NodeConfig.objects.create(
                node=spine, version=version, content=f"v{version}", sha256="x", origin="manual"
            )
        first = NodeConfig.objects.create(
            node=leaf, version=1, content="leaf v1", sha256="x", origin="manual"
        )
        NodeConfig.objects.create(
            node=leaf, version=2, content="leaf v2", sha256="x", origin="manual"
        )
        leaf.startup_choice = Node.StartupChoice.VERSION
        leaf.startup_version = first
        leaf.save()
        operation = self.start()
        contents = files_of(job_of(operation, Job.Type.LAB_DEPLOY).payload)
        self.assertEqual(contents, {"configs/spine1.cfg": "v2", "configs/leaf1.cfg": "leaf v1"})
        operation.refresh_from_db()
        self.assertIn("configs: leaf1 v1, spine1 v2 (saved); apps: none", operation.log)

    def test_startup_files_escaped(self) -> None:
        """A saved version is escaped for containerlab; the template default is not."""
        spine = self.lab.nodes.get(name="spine1")
        NodeConfig.objects.create(
            node=spine,
            version=1,
            content="description ${HOME} {{x}}",
            sha256="x",
            origin="manual",
        )
        leaf = self.lab.nodes.get(name="leaf1")
        leaf.template.startup_config = "hostname {{ .ShortName }}"
        leaf.template.save()
        contents = files_of(job_of(self.start(), Job.Type.LAB_DEPLOY).payload)
        self.assertEqual(
            contents,
            {
                "configs/spine1.cfg": 'description $${HOME} {{"{{"}}x}}',
                "configs/leaf1.cfg": "hostname {{ .ShortName }}",
            },
        )

    def test_images_payload(self) -> None:
        """``images.ensure`` lists the live library copy of each image the nodes use."""
        images = job_of(self.start(), Job.Type.IMAGES_ENSURE).payload["images"]
        self.assertEqual([image["reference"] for image in images], ["ghcr.io/nokia/srlinux:25.7.1"])
        self.assertTrue(images[0]["url"].startswith("https://netstudio.example.com/daemon/v1/"))

    def test_volumes_payload(self) -> None:
        """App volumes go in the payload; a cleared one is recreated empty."""
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        volume = lab.volumes.get()
        volume.status = NodeVolume.Status.CLEAR_PENDING
        volume.save()
        payload = job_of(start_lab(lab, self.user), Job.Type.LAB_DEPLOY).payload
        self.assertEqual(
            payload["volumes"],
            [{"id": volume.pk, "docker_name": volume.docker_name, "recreate": True}],
        )

    def test_first_start_takes_the_block_of_fixed_addresses(self) -> None:
        """A fixed address picks its pool block for the subnet when it is free."""
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        start_lab(lab, self.user)
        lab.refresh_from_db()
        self.assertEqual(lab.mgmt_subnet, "172.20.251.0/24")
        addresses = dict(lab.nodes.values_list("name", "mgmt_ipv4"))
        self.assertEqual(addresses, {"n1": "172.20.251.11", "n2": "172.20.251.12", "n3": None})

    def test_block_of_fixed_addresses_taken(self) -> None:
        """When another lab holds that block, the start is refused: the address is outside."""
        make_lab(self.user, self.host, name="other", mgmt_subnet="172.20.251.0/24")
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        with self.assertRaisesMessage(LabActionRefused, "has errors"):
            start_lab(lab, self.user)
        lab.refresh_from_db()
        self.assertEqual(lab.mgmt_subnet, "")
        self.assertEqual(lab.state, Lab.State.DRAFT)
        self.assertFalse(Operation.objects.exclude(kind=Operation.Kind.TOPOLOGY_SAVE).exists())

    def test_block_of_fixed_addresses_used_by_a_hand_run_lab(self) -> None:
        """A lab started by hand on that block: refused with the reason, no subnet kept."""
        UnmanagedLab.objects.create(
            host=self.host, name="byhand", subnet="172.20.251.0/24", seen_at=timezone.now()
        )
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        with self.assertRaisesMessage(LabActionRefused, "lab started by hand byhand"):
            start_lab(lab, self.user)
        lab.refresh_from_db()
        self.assertEqual(lab.mgmt_subnet, "")
        self.assertEqual(lab.state, Lab.State.DRAFT)

    def test_block_of_fixed_addresses_used_by_an_external_network(self) -> None:
        """An external network of the host on that block: refused with the reason."""
        HostExternalNetwork.objects.create(
            host=self.host,
            docker_network="clab-ext",
            subnet="172.20.251.0/24",
            gateway="172.20.251.254",
        )
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        with self.assertRaisesMessage(LabActionRefused, "external network clab-ext"):
            start_lab(lab, self.user)
        lab.refresh_from_db()
        self.assertEqual(lab.mgmt_subnet, "")

    def test_subnet_kept(self) -> None:
        """A second start keeps the subnet and the addresses."""
        self.run_start()
        stop = stop_lab(self.lab, self.user)
        run_job(stop.jobs.get(), {})
        operation = self.start()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.mgmt_subnet, "172.20.0.0/24")
        self.assertEqual(self.lab.nodes.get(name="leaf1").mgmt_ipv4, "172.20.0.11")
        self.assertEqual(operation.jobs.first().type, Job.Type.IMAGES_ENSURE)

    def test_refused_without_write_access(self) -> None:
        """A user without write access cannot start the lab."""
        for user in (make_user("bob"), make_user("vera", Role.VIEWER)):
            with self.assertRaises(PermissionDenied):
                start_lab(self.lab, user)
        self.assertFalse(Operation.objects.exclude(kind=Operation.Kind.TOPOLOGY_SAVE).exists())

    def test_refused_without_nodes(self) -> None:
        """An empty topology does not start; the start dialog says so up front."""
        lab = make_lab(self.user, self.host, "empty")
        self.assertEqual(start_blocker(lab), "empty has no node: add nodes in the studio first.")
        with self.assertRaisesMessage(LabActionRefused, "add nodes in the studio first"):
            start_lab(lab, self.user)
        lab.refresh_from_db()
        self.assertEqual(lab.state, Lab.State.DRAFT)

    def test_refused_when_an_image_cannot_be_sent(self) -> None:
        """A ready image with no archive and not on the host is refused before any job:
        the start dialog says how to fix it, the lab stays a draft."""
        HostImage.objects.filter(host=self.host).delete()
        missing = (
            "ghcr.io/nokia/srlinux:25.7.1 is not on lab-host-1 and the library has no archive"
            " of it to send: "
        )
        admin = make_user("ada", Role.ADMINISTRATOR)
        self.assertEqual(
            start_blocker(self.lab, admin),
            missing + "pull it again from the Images page.",
        )
        # A Lab user has no Images page: an administrator pulls it.
        self.assertEqual(
            start_blocker(self.lab, self.user),
            missing + "ask an administrator to pull it again.",
        )
        with self.assertRaisesMessage(LabActionRefused, missing + "ask an administrator"):
            self.start()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DRAFT)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_START).exists())
        # The start pulls a new copy first when the user ticks it: not refused for that one.
        Image.objects.filter(reference="ghcr.io/nokia/srlinux:25.7.1").update(update_available=True)
        self.assertNotIn("srlinux:25.7.1", start_blocker(self.lab, self.user))

    def test_refused_without_the_pull_box(self) -> None:
        """An archive-less image with a newer version is refused unless the user ticks it in
        the start dialog; the refusal names it and points at the box."""
        HostImage.objects.filter(host=self.host).delete()
        reference = "ghcr.io/nokia/srlinux:25.7.1"
        Image.objects.filter(reference=reference).update(update_available=True)
        with self.assertRaisesMessage(
            LabActionRefused,
            f"{reference} is not on lab-host-1 and the library has no archive of it to send:"
            ' ask an administrator to pull it again, or tick it under "Pull the new versions'
            ' before starting".',
        ):
            start_lab(self.lab, self.user)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.LAB_START).exists())
        operation = start_lab(self.lab, self.user, update_images=[reference])
        self.assertEqual(operation.kind, Operation.Kind.LAB_START)
        self.assertEqual(operation.options["update_images"], [reference])

    def test_upload_advice_per_role(self) -> None:
        """An uploaded image is uploaded again: by the user from the Images page if they are
        an administrator, else by an administrator; no pull box for it."""
        HostImage.objects.filter(host=self.host).delete()
        Image.objects.filter(reference="ghcr.io/nokia/srlinux:25.7.1").update(
            source=Image.Source.UPLOAD, update_available=True
        )
        admin = make_user("ada", Role.ADMINISTRATOR)
        self.assertTrue(
            start_blocker(self.lab, admin).endswith(
                "upload its archive again from the Images page."
            )
        )
        self.assertTrue(
            start_blocker(self.lab, self.user).endswith(
                "ask an administrator to upload its archive again."
            )
        )

    def test_refused_when_host_offline(self) -> None:
        """The host must be online."""
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaisesMessage(LabActionRefused, "is offline"):
            self.start()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DRAFT)

    def test_refused_with_the_reason_of_a_host_in_error(self) -> None:
        """A host whose daemon found lab isolation cannot work: the start says why."""
        self.host.facts = {
            **self.host.facts,
            "isolation_ok": False,
            "isolation_error": "lab isolation cannot be enforced: no DROP rule",
        }
        self.host.save()
        self.host.refresh_status()
        reason = "Lab isolation cannot be enforced: no DROP rule."
        operations = Operation.objects.count()
        self.assertIn(reason, start_blocker(self.lab, self.user))
        with self.assertRaisesMessage(LabActionRefused, "is in error, cannot start the lab: "):
            self.start()
        with self.assertRaisesMessage(LabActionRefused, reason):
            self.start()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DRAFT)
        self.assertEqual(Operation.objects.count(), operations, "no job is queued")

    def test_refused_with_errors(self) -> None:
        """A lab whose topology has errors does not start; nothing is allocated."""
        self.lab.nodes.filter(name="spine1").update(image_reference="unknown.example.net/missing:1")
        with self.assertRaisesMessage(LabActionRefused, "missing:1 is not in the library"):
            self.start()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.mgmt_subnet, "")
        self.assertFalse(self.lab.nodes.filter(mgmt_ipv4__isnull=False).exists())

    def test_refused_when_deployed(self) -> None:
        """A running lab cannot start again."""
        self.run_start()
        with self.assertRaisesMessage(LabActionRefused, "is running: cannot start"):
            self.start()

    def test_busy(self) -> None:
        """Another lab operation in progress gives ``LabBusy``."""
        Operation.objects.create(kind=Operation.Kind.TOPOLOGY_SAVE, lab=self.lab)
        with self.assertRaisesMessage(LabBusy, "Save topology is in progress"):
            self.start()
        Operation.objects.create(kind=Operation.Kind.GIT_PUSH, lab=self.lab)
        Operation.objects.filter(kind=Operation.Kind.TOPOLOGY_SAVE).update(status="succeeded")
        self.start()


class StartResultTests(LabTestCase):
    """What the daemon reports at start: running, degraded, failed."""

    def test_running(self) -> None:
        """Every node running: the lab is running, nodes have their containers."""
        operation = self.run_start()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        spine = self.lab.nodes.get(name="spine1")
        self.assertEqual(spine.runtime_state, Node.RuntimeState.RUNNING)
        self.assertEqual(spine.container_id, "c-spine1")
        self.assertIsNotNone(spine.runtime_seen_at)
        self.assertIn("Lab dc-fabric is running.", operation.log)

    def test_degraded(self) -> None:
        """A node not running: the lab is degraded and the log names it."""
        operation = self.run_start(leaf1="exited")
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)
        self.assertIn("Nodes not running: leaf1.", operation.log)

    def test_unknown_state(self) -> None:
        """A container state the model does not know is stored as unknown."""
        self.run_start(leaf1="restarting")
        self.assertEqual(self.lab.nodes.get(name="leaf1").runtime_state, Node.RuntimeState.UNKNOWN)
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)

    def test_missing_node(self) -> None:
        """A node reported ``missing`` (no container) is unknown with no container id."""
        self.run_start(leaf1="missing")
        leaf = self.lab.nodes.get(name="leaf1")
        self.assertEqual((leaf.runtime_state, leaf.container_id), (Node.RuntimeState.UNKNOWN, ""))
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)

    def test_deploy_fails(self) -> None:
        """A failed job fails the operation and the lab; inspect never runs."""
        operation = self.start()
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), {"images": []})
        run_job(job_of(operation, Job.Type.LAB_DEPLOY), error="host port already in use: 20022/tcp")
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertEqual(operation.summary, "host port already in use: 20022/tcp")
        self.assertEqual(self.lab.state, Lab.State.FAILED)
        self.assertEqual(job_of(operation, Job.Type.LAB_INSPECT).status, Job.Status.QUEUED)
        self.assertIn("Lab dc-fabric is failed.", operation.log)

    def test_retry_after_failure_destroys_first(self) -> None:
        """A start from failed cleans the host first (``lab.destroy``)."""
        operation = self.start()
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), error="no space left")
        retry = self.start()
        self.assertEqual(
            list(retry.jobs.values_list("type", flat=True)),
            ["lab.destroy", "images.ensure", "lab.deploy", "lab.inspect"],
        )

    def test_bad_result_fails_the_job(self) -> None:
        """A result that does not match the contract fails the job and the lab."""
        operation = self.start()
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), {"images": []})
        job = run_job(job_of(operation, Job.Type.LAB_DEPLOY), {"nodes": "spine1"})
        self.assertEqual(job.status, Job.Status.FAILED)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.FAILED)

    def test_pending_forwards_deployed(self) -> None:
        """A successful deploy applies pending rules."""
        spine = self.lab.nodes.get(name="spine1")
        add = PortForward.objects.create(lab=self.lab, node=spine, node_port=22, host_port=20022)
        gone = PortForward.objects.create(
            lab=self.lab,
            node=spine,
            node_port=830,
            host_port=20830,
            status=PortForward.Status.PENDING_REMOVE,
        )
        operation = self.run_start()
        add.refresh_from_db()
        self.assertEqual(add.status, PortForward.Status.DEPLOYED)
        self.assertIsNotNone(add.deployed_at)
        self.assertFalse(PortForward.objects.filter(pk=gone.pk).exists())
        self.assertIn("Port forwards applied: 1 added, 1 removed.", operation.log)
        self.assertIn("forwards: 20022→spine1:22\n", operation.log)

    def test_forwards_line(self) -> None:
        """The deploy logs the published forwards, four per line."""
        spine = self.lab.nodes.get(name="spine1")
        for index, port in enumerate((22, 23, 80, 443, 161)):
            protocol = PortForward.Protocol.UDP if port == 161 else PortForward.Protocol.TCP
            PortForward.objects.create(
                lab=self.lab,
                node=spine,
                node_port=port,
                protocol=protocol,
                host_port=20020 + index,
            )
        operation = self.run_start()
        self.assertIn(
            "forwards: 20020→spine1:22 20021→spine1:23 20022→spine1:80 20023→spine1:443\n",
            operation.log,
        )
        self.assertIn("forwards: 20024→spine1:161/udp\n", operation.log)

    def test_no_forwards(self) -> None:
        """A lab without port forwards says so."""
        self.assertIn("forwards: none", self.run_start().log)

    def finish_start(self, operation: Operation) -> Operation:
        """Answer every job of a start already queued; return the operation reloaded."""
        for job in operation.jobs.order_by("sequence"):
            result = nodes_result(self.lab) if job.type.startswith("lab.") else {}
            if job.type == Job.Type.IMAGES_ENSURE:
                result = {"images": []}
            run_job(job, result)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        return operation

    def rule(self, node_port: int, status: str) -> PortForward:
        """Create a rule of spine1 on host port ``20000 + node_port`` with ``status``."""
        spine = self.lab.nodes.get(name="spine1")
        return PortForward.objects.create(
            lab=self.lab,
            node=spine,
            node_port=node_port,
            host_port=20000 + node_port,
            status=status,
        )

    def test_changes_while_deploying_wait(self) -> None:
        """A change made while the start runs waits for the next start."""
        status = PortForward.Status
        add = self.rule(22, status.PENDING_ADD)
        kept = self.rule(830, status.DEPLOYED)
        gone = self.rule(443, status.PENDING_REMOVE)
        untouched = self.rule(80, status.DEPLOYED)
        operation = self.start()
        self.assertEqual(
            sorted(operation.options["forwards"]), sorted([add.pk, kept.pk, untouched.pk])
        )
        self.lab.refresh_from_db()
        spine = self.lab.nodes.get(name="spine1")
        change = forwards.change_forwards(
            self.lab,
            adds=[forwards.NewForward(node=spine, node_port=8080)],
            removes=[kept, add],
            user=self.user,
        )
        late = change.added[0]
        self.assertEqual(late.status, status.PENDING_ADD)
        forwards.discard_forward(gone, self.user)
        self.finish_start(operation)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        states = dict(self.lab.port_forwards.values_list("pk", "status"))
        self.assertEqual(
            states,
            {
                add.pk: status.PENDING_REMOVE,
                kept.pk: status.PENDING_REMOVE,
                gone.pk: status.PENDING_ADD,
                untouched.pk: status.DEPLOYED,
                late.pk: status.PENDING_ADD,
            },
        )
        self.assertEqual(self.lab.pending_forward_changes, 4)

    def test_removed_while_deploying_keeps_its_port(self) -> None:
        """A published rule removed or discarded during the start keeps its host port.

        ``add`` is removed (``pending_remove``) then the removal discarded (``deployed``);
        ``other`` has its add discarded: published, it stays ``pending_remove``. A rule added
        and removed during the start is deleted.
        """
        status = PortForward.Status
        add = self.rule(22, status.PENDING_ADD)
        other = self.rule(830, status.PENDING_ADD)
        operation = self.start()
        self.lab.refresh_from_db()
        forwards.change_forwards(self.lab, removes=[add], user=self.user)
        forwards.discard_all(self.lab, self.user)
        spine = self.lab.nodes.get(name="spine1")
        late = forwards.change_forwards(
            self.lab, adds=[forwards.NewForward(node=spine, node_port=8080)], user=self.user
        ).added[0]
        forwards.change_forwards(self.lab, removes=[late], user=self.user)
        self.assertFalse(PortForward.objects.filter(pk=late.pk).exists())
        self.assertEqual(
            dict(self.lab.port_forwards.values_list("pk", "status")),
            {add.pk: status.DEPLOYED, other.pk: status.PENDING_REMOVE},
        )
        self.finish_start(operation)
        self.assertEqual(
            dict(self.lab.port_forwards.values_list("pk", "status")),
            {add.pk: status.DEPLOYED, other.pk: status.PENDING_REMOVE},
        )

    def test_volumes_created(self) -> None:
        """Volumes created by the deploy are recorded; a cleared one is active again."""
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        volume = lab.volumes.get()
        volume.status = NodeVolume.Status.CLEAR_PENDING
        volume.save()
        operation = start_lab(lab, self.user)
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), {"images": []})
        created = {"volumes": [{"docker_name": volume.docker_name, "status": "created"}]}
        run_job(job_of(operation, Job.Type.LAB_DEPLOY), {**nodes_result(lab), **created})
        volume.refresh_from_db()
        self.assertEqual(volume.status, NodeVolume.Status.ACTIVE)
        self.assertEqual(volume.size_bytes, 0)
        self.assertIsNotNone(volume.created_on_host_at)
        operation.refresh_from_db()
        self.assertNotIn("Warning", operation.log)

    def test_volume_expected_on_the_host(self) -> None:
        """A volume created empty while it was on the host is logged as a warning."""
        lab = make_lab(self.user, self.host, name="linux-3")
        save_topology(lab, load_topology("linux-3"), self.user, None)
        volume = lab.volumes.get()
        NodeVolume.objects.filter(pk=volume.pk).update(created_on_host_at="2026-10-01T10:00Z")
        operation = start_lab(lab, self.user)
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), {"images": []})
        created = {"volumes": [{"docker_name": volume.docker_name, "status": "created"}]}
        run_job(job_of(operation, Job.Type.LAB_DEPLOY), {**nodes_result(lab), **created})
        operation.refresh_from_db()
        self.assertIn(
            "Warning: volume data of n3 was expected on the host and was created empty.",
            operation.log,
        )


class DestroyLabIdTests(LabTestCase):
    """A ``lab.destroy`` names the lab it is meant for (``lab_id``) to a daemon that checks it,
    and the containers of a deploy carry that id: a destroy queued under a name another lab
    took since is refused on the host."""

    def checking(self, on: bool = True) -> None:
        """The daemon of the host reports that it checks the lab id of a destroy."""
        Host.objects.filter(pk=self.host.pk).update(
            facts={**self.host.facts, "destroy_checks_lab_id": on}
        )
        self.lab.refresh_from_db()

    def test_every_destroy_carries_the_lab_id(self) -> None:
        from apps.operations.services.volumes import delete_jobs

        self.checking()
        expected = {"name": "dc-fabric", "lab_id": self.lab.pk}
        self.run_start()
        stop = stop_lab(self.lab, self.user)
        self.assertEqual(stop.jobs.get().payload, expected)
        run_job(stop.jobs.get(), {"leftovers": []})
        self.lab.refresh_from_db()
        self.assertEqual(delete_jobs(self.lab)[0], (Job.Type.LAB_DESTROY, expected))
        self.run_start()
        force = force_stop_lab(self.lab, self.user)
        self.assertEqual(force.jobs.get().payload, expected)
        run_job(force.jobs.get(), error="docker not answering")
        self.lab.refresh_from_db()
        self.assertEqual(self.start().jobs.first().payload, expected, "cleanup of a start")

    def test_an_older_daemon_gets_the_name_only(self) -> None:
        """A daemon that does not report the check refuses a payload with a key it does not
        know: it gets the destroy of before."""
        self.checking(False)
        self.run_start()
        self.assertEqual(stop_lab(self.lab, self.user).jobs.get().payload, {"name": "dc-fabric"})

    def test_deploy_labels_the_containers(self) -> None:
        """Each node of the topology of a deploy carries the lab id (``netstudio.lab``),
        whatever the daemon; the export and the preview do not."""
        deploy = self.start().jobs.get(type=Job.Type.LAB_DEPLOY)
        nodes = yaml.safe_load(daemon_payload(deploy.payload)["yaml"])["topology"]["nodes"]
        for name, node in nodes.items():
            self.assertEqual(node["labels"], {"netstudio.lab": str(self.lab.pk)}, name)


class StopPauseResumeTests(LabTestCase):
    """Stop with destroy, pause, resume and node restart."""

    def test_stop(self) -> None:
        """Stop destroys the lab: stopping, then stopped; containers forgotten."""
        self.run_start()
        operation = stop_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.LAB_DESTROY)
        self.assertEqual(job.payload, {"name": "dc-fabric"})
        run_job(job, {"leftovers": ["clab-park-clab-dc-fabric-leaf1"]})
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.assertIn("left on the host: clab-park-clab-dc-fabric-leaf1", operation.log)
        spine = self.lab.nodes.get(name="spine1")
        self.assertEqual((spine.container_id, spine.runtime_state), ("", "unknown"))
        self.assertEqual(self.lab.mgmt_subnet, "172.20.0.0/24")

    def pending_rules(self) -> tuple[PortForward, PortForward]:
        """Add a ``pending_add`` and a ``pending_remove`` rule to the running lab."""
        spine = self.lab.nodes.get(name="spine1")
        added = PortForward.objects.create(
            lab=self.lab,
            node=spine,
            node_port=22,
            host_port=20022,
            status=PortForward.Status.PENDING_ADD,
        )
        removed = PortForward.objects.create(
            lab=self.lab,
            node=spine,
            node_port=830,
            host_port=20830,
            status=PortForward.Status.PENDING_REMOVE,
        )
        return added, removed

    def test_stop_settles_pending_forwards(self) -> None:
        """Once destroyed, the lab has no pending rule: a pending removal is gone,
        a pending addition is deployed at the next start."""
        self.run_start()
        added, removed = self.pending_rules()
        version = Lab.objects.get(pk=self.lab.pk).topology_version
        operation = stop_lab(self.lab, self.user)
        self.assertEqual(self.lab.port_forwards.count(), 2)  # still pending while it stops
        run_job(operation.jobs.get(), {})
        operation.refresh_from_db()
        added.refresh_from_db()
        self.assertEqual(added.status, PortForward.Status.DEPLOYED)
        self.assertFalse(PortForward.objects.filter(pk=removed.pk).exists())
        self.assertIn("Pending port forwards settled: 1 kept, 1 removed", operation.log)
        self.assertGreater(Lab.objects.get(pk=self.lab.pk).topology_version, version)

    def test_failed_stop_keeps_pending_forwards(self) -> None:
        """A failed destroy leaves the lab deployed (failed): its rules stay pending."""
        self.run_start()
        added, removed = self.pending_rules()
        operation = stop_lab(self.lab, self.user)
        run_job(operation.jobs.get(), error="destroy failed")
        added.refresh_from_db()
        removed.refresh_from_db()
        self.assertEqual(added.status, PortForward.Status.PENDING_ADD)
        self.assertEqual(removed.status, PortForward.Status.PENDING_REMOVE)

    def test_force_stop_settles_pending_forwards(self) -> None:
        """A force stop marks the lab stopped at once: its rules are settled at once too."""
        self.run_start()
        added, removed = self.pending_rules()
        force_stop_lab(self.lab, self.user)
        added.refresh_from_db()
        self.assertEqual(added.status, PortForward.Status.DEPLOYED)
        self.assertFalse(PortForward.objects.filter(pk=removed.pk).exists())

    def test_stop_with_extraction(self) -> None:
        """Extract configurations first: ``config.save``, then the destroy once all are saved.

        The lab keeps running during the extraction: it stays as it was until the
        extraction is over.
        """
        self.run_start()
        operation = stop_lab(self.lab, self.user, extract_configs=True)
        save = operation.jobs.get()
        self.assertEqual(save.type, Job.Type.CONFIG_SAVE)
        self.assertEqual(save.payload, {"lab": "dc-fabric", "nodes": ["leaf1", "spine1"]})
        self.assertEqual(operation.options, {"extract_configs": True, "more_jobs": True})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        content = base64.b64encode(b"hostname r\n").decode()
        run_job(save, {"nodes": [{"name": n, "content": content} for n in ("leaf1", "spine1")]})
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        self.assertEqual(operation.status, Operation.Status.RUNNING)
        destroy = operation.jobs.get(sequence=1)
        self.assertEqual(destroy.type, Job.Type.LAB_DESTROY)
        run_job(destroy, {"leftovers": []})
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(self.lab.state, Lab.State.STOPPED)

    def test_failed_extraction_asks_the_user(self) -> None:
        """A daemon that cannot extract: the stop waits, the lab keeps running."""
        self.run_start()
        operation = stop_lab(self.lab, self.user, extract_configs=True)
        run_job(operation.jobs.get(), error='This daemon does not handle "config.save" jobs')
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.WAITING_USER)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertEqual(sorted(operation.options["extract_failed"]), ["leaf1", "spine1"])
        self.assertEqual(operation.jobs.count(), 1)

        # Stop anyway: the destroy job comes, the lab stops.
        go_on_without_configs(self.lab, self.user)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        run_job(operation.jobs.get(type=Job.Type.LAB_DESTROY), {"leftovers": []})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)

    def test_failed_extraction_cancelled(self) -> None:
        """Cancel after a failed extraction: nothing stopped, the lab keeps running."""
        self.run_start()
        operation = pause_lab(self.lab, self.user, extract_configs=True)
        content = base64.b64encode(b"hostname r\n").decode()
        result = {
            "nodes": [{"name": "leaf1", "error": "timeout"}, {"name": "spine1", "content": content}]
        }
        run_job(operation.jobs.get(), result)
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.WAITING_USER)
        self.assertEqual(operation.options["extract_failed"], {"leaf1": "timeout"})
        cancel_after_extraction(self.lab, self.user)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.CANCELLED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertEqual(operation.jobs.count(), 1)

    def test_stop_fails(self) -> None:
        """A failed destroy leaves the lab failed; it can be stopped again."""
        self.run_start()
        operation = stop_lab(self.lab, self.user)
        run_job(operation.jobs.get(), error="lab not found on the host")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.FAILED)
        stop_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)

    def test_stop_refused_when_stopped(self) -> None:
        """A draft lab has nothing to stop."""
        with self.assertRaisesMessage(LabActionRefused, "is draft: cannot stop"):
            stop_lab(self.lab, self.user)

    def test_pause_and_resume(self) -> None:
        """Pause stops the nodes, resume starts them and inspects."""
        self.run_start()
        pause = pause_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.PAUSING)
        job = pause.jobs.get()
        self.assertEqual(job.type, Job.Type.LAB_STOP_NODES)
        run_job(job, nodes_result(self.lab, "exited"))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.PAUSED)
        self.assertEqual(self.lab.nodes.get(name="leaf1").runtime_state, "paused")
        self.assertEqual(self.lab.nodes.get(name="leaf1").container_id, "c-leaf1")

        resume = resume_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RESUMING)
        self.assertEqual(
            list(resume.jobs.values_list("type", flat=True)),
            [Job.Type.LAB_START_NODES, Job.Type.LAB_INSPECT],
        )
        for job in resume.jobs.order_by("sequence"):
            run_job(job, nodes_result(self.lab))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_pause_fails(self) -> None:
        """A failed pause leaves the lab failed."""
        self.run_start()
        run_job(pause_lab(self.lab, self.user).jobs.get(), error="docker stop failed")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.FAILED)

    def test_resume_needs_the_host(self) -> None:
        """Resume waits for an online host."""
        self.run_start()
        run_job(pause_lab(self.lab, self.user).jobs.get(), nodes_result(self.lab, "exited"))
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaisesMessage(LabActionRefused, "cannot resume the lab"):
            resume_lab(self.lab, self.user)

    def test_restart_node(self) -> None:
        """Restart the node that was down: the lab is running again."""
        self.run_start(leaf1="exited")
        leaf = self.lab.nodes.get(name="leaf1")
        operation = restart_node(self.lab, leaf, self.user)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)
        restart = job_of(operation, Job.Type.NODE_RESTART)
        self.assertEqual(restart.payload, {"lab": "dc-fabric", "node": "leaf1"})
        node = {"name": "leaf1", "container_id": "c-new", "state": "running", "mgmt_ipv4": ""}
        run_job(restart, {"node": node})
        leaf.refresh_from_db()
        self.assertEqual((leaf.runtime_state, leaf.container_id), ("running", "c-new"))
        run_job(job_of(operation, Job.Type.LAB_INSPECT), nodes_result(self.lab))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_restart_node_fails(self) -> None:
        """A failed restart leaves the lab as it was."""
        self.run_start()
        leaf = self.lab.nodes.get(name="leaf1")
        operation = restart_node(self.lab, leaf, self.user)
        run_job(job_of(operation, Job.Type.NODE_RESTART), error="no such container")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_restart_node_with_peers(self) -> None:
        """Peers to restart must be running nodes linked to the node."""
        self.run_start()
        leaf1, spine1 = self.lab.nodes.get(name="leaf1"), self.lab.nodes.get(name="spine1")
        with self.assertRaisesMessage(LabActionRefused, "leaf1 is not a running node linked"):
            restart_node(self.lab, leaf1, self.user, [leaf1])
        Node.objects.filter(pk=spine1.pk).update(runtime_state=Node.RuntimeState.EXITED)
        with self.assertRaisesMessage(LabActionRefused, "spine1 is not a running node linked"):
            restart_node(self.lab, leaf1, self.user, [spine1])
        Node.objects.filter(pk=spine1.pk).update(runtime_state=Node.RuntimeState.RUNNING)
        operation = restart_node(self.lab, leaf1, self.user, [spine1])
        restart = job_of(operation, Job.Type.NODE_RESTART)
        self.assertEqual(restart.payload["restart_peers"], ["spine1"])

    def test_restart_node_of_another_lab(self) -> None:
        """The node must belong to the lab."""
        self.run_start()
        other = make_lab(self.user, self.host, name="other")
        node = Node.objects.create(
            lab=other, template=self.templates["srl"], name="x", cpu=1, memory_mb=1
        )
        with self.assertRaises(LabActionRefused):
            restart_node(self.lab, node, self.user)

    def test_deployed_name_after_rename(self) -> None:
        """Jobs on a deployed lab use the name it was deployed with."""
        self.run_start()
        self.lab.name = "renamed"
        self.lab.save()
        self.assertEqual(deployed_name(self.lab), "dc-fabric")
        operation = stop_lab(self.lab, self.user)
        self.assertEqual(operation.jobs.get().payload["name"], "dc-fabric")


class RenamedLabDestroyTests(LabTestCase):
    """A lab stopped and renamed, and a new lab that took its old name on the same host.

    The daemon destroys by name only: a destroy of the renamed lab under its old name would
    remove the containers of the new lab.
    """

    def run_stop(self) -> None:
        """Stop the lab and answer its destroy: nothing of it is left on the host."""
        operation = stop_lab(self.lab, self.user)
        run_job(job_of(operation, Job.Type.LAB_DESTROY), {})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)

    def force_stop_not_cleaned(self) -> None:
        """Force stop the lab; its destroy fails: the leftovers stay under its name."""
        operation = force_stop_lab(self.lab, self.user)
        run_job(job_of(operation, Job.Type.LAB_DESTROY), error="host busy")
        self.lab.refresh_from_db()
        self.assertTrue(self.lab.cleanup_pending)

    def rename(self, name: str = "dc-old") -> None:
        """Rename the stopped lab, as its settings do."""
        self.lab.name = name
        self.lab.save()

    def start_new_lab(self) -> Lab:
        """Create and start a lab named ``dc-fabric``, the old name, on the same host."""
        other = make_lab(self.user, self.host)
        save_topology(other, two_routers(), self.user, None)
        operation = start_lab(other, self.user)
        for job in operation.jobs.order_by("sequence"):
            result = nodes_result(other) if job.type.startswith("lab.") else {}
            if job.type == Job.Type.IMAGES_ENSURE:
                result = {"images": []}
            run_job(job, result)
        other.refresh_from_db()
        self.assertEqual(other.state, Lab.State.RUNNING)
        return other

    def destroyed_names(self, operation: Operation) -> list[str]:
        """Return the names the ``lab.destroy`` jobs of ``operation`` target."""
        jobs = operation.jobs.filter(type=Job.Type.LAB_DESTROY)
        return [job.payload["name"] for job in jobs]

    def test_deployed_name_after_a_clean_stop_and_rename(self) -> None:
        """A successful destroy since the deploy: the lab goes by its new name."""
        self.run_start()
        self.run_stop()
        self.rename()
        self.assertEqual(deployed_name(self.lab), "dc-old")

    def test_delete_spares_the_lab_that_took_the_name(self) -> None:
        """Delete of the renamed lab destroys its new name, not the old one."""
        self.run_start()
        self.run_stop()
        self.rename()
        self.start_new_lab()
        operation = delete_lab(self.lab, self.user)
        self.assertEqual(self.destroyed_names(operation), ["dc-old"])

    def test_delete_with_cleanup_pending_skips_the_destroy(self) -> None:
        """Leftovers under the old name, which another lab now holds: no destroy, the log says
        why."""
        self.run_start()
        self.force_stop_not_cleaned()
        self.rename()
        self.start_new_lab()
        operation = delete_lab(self.lab, self.user)
        self.assertEqual(self.destroyed_names(operation), [])
        operation.refresh_from_db()
        self.assertIn(
            "Removal of the containers skipped. The lab dc-fabric now goes by the name",
            operation.log,
        )

    def test_force_stop_skips_the_destroy(self) -> None:
        """A force stop of a lab whose deployed name another lab holds sends nothing."""
        self.run_start()
        self.force_stop_not_cleaned()
        self.rename()
        self.start_new_lab()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.FAILED)
        self.lab.refresh_from_db()
        operation = force_stop_lab(self.lab, self.user)
        self.assertEqual(self.destroyed_names(operation), [])
        operation.refresh_from_db()
        self.assertIn("nothing sent to the host", operation.log)

    def test_start_with_cleanup_pending_skips_the_destroy(self) -> None:
        """The start of the renamed lab does not destroy the name another lab holds first."""
        self.run_start()
        self.force_stop_not_cleaned()
        self.rename()
        self.start_new_lab()
        operation = start_lab(self.lab, self.user)
        self.assertEqual(self.destroyed_names(operation), [])
        self.assertEqual(job_of(operation, Job.Type.LAB_DEPLOY).payload["name"], "dc-old")

    def test_cancelled_start_destroys_the_new_name(self) -> None:
        """A stop while the start of the renamed lab waits for the host: its own name."""
        self.run_start()
        self.run_stop()
        self.rename()
        self.start_new_lab()
        start_lab(self.lab, self.user)
        operation = stop_lab(self.lab, self.user)
        self.assertEqual(self.destroyed_names(operation), ["dc-old"])

    def test_stop_from_failed_destroys_the_new_name(self) -> None:
        """A start of the renamed lab that fails before its deploy: the stop from ``failed``
        destroys the new name."""
        self.run_start()
        self.run_stop()
        self.rename()
        self.start_new_lab()
        start = start_lab(self.lab, self.user)
        run_job(job_of(start, Job.Type.IMAGES_ENSURE), error="pull failed")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.FAILED)
        operation = stop_lab(self.lab, self.user)
        self.assertEqual(self.destroyed_names(operation), ["dc-old"])

    def test_delete_spares_a_lab_deployed_under_the_name(self) -> None:
        """A lab deployed under a name, then renamed: another lab of that name with leftovers
        is deleted without a destroy."""
        self.run_start()
        self.rename("dc-renamed")  # a running lab cannot be renamed: the test forces it
        other = make_lab(self.user, self.host, state=Lab.State.STOPPED, cleanup_pending=True)
        operation = delete_lab(other, self.user)
        self.assertEqual(self.destroyed_names(operation), [])
        operation.refresh_from_db()
        self.assertIn("The lab dc-renamed now goes by the name dc-fabric", operation.log)


class ContractTests(LabTestCase):
    """The payloads match ``tests/contract/labs.json``: the daemon refuses unknown keys."""

    def contract_keys(self) -> dict[str, set[str]]:
        """Return the payload keys of each job type queued in ``labs.json``."""
        path = Path(settings.BASE_DIR) / "tests" / "contract" / "labs.json"
        keys: dict[str, set[str]] = {}
        for step in json.loads(path.read_text())["steps"]:
            if step.get("server") == "queue_job":
                keys.setdefault(step["type"], set()).update(step["payload"])
        return keys

    def test_payload_keys(self) -> None:
        """Start, restart, stop a node, pause, resume and stop queue the keys of the contract
        (a daemon that checks the lab id of a destroy, as the contract's)."""
        Host.objects.filter(pk=self.host.pk).update(
            facts={**self.host.facts, "destroy_checks_lab_id": True}
        )
        operations = [self.run_start()]
        leaf = self.lab.nodes.get(name="leaf1")
        for action in (
            lambda: restart_node(self.lab, leaf, self.user),
            lambda: stop_node(self.lab, leaf, self.user),
            lambda: pause_lab(self.lab, self.user),
            lambda: resume_lab(self.lab, self.user),
            lambda: stop_lab(self.lab, self.user),
        ):
            operation = action()
            for job in operation.jobs.order_by("sequence"):
                result = {"node": {"name": "leaf1", "state": RUNNING}}
                if job.type != Job.Type.NODE_RESTART:
                    result = nodes_result(self.lab)
                run_job(job, result)
            self.lab.refresh_from_db()
            operations.append(operation)
        contract = self.contract_keys()
        seen = set()
        for operation in operations:
            for job in operation.jobs.exclude(type=Job.Type.IMAGES_ENSURE):
                seen.add(job.type)
                # ``files`` of node.restart is optional: only a new startup configuration;
                # ``nodes`` of the node lifecycle jobs only for some nodes.
                optional = {
                    Job.Type.NODE_RESTART: {"files"},
                    Job.Type.LAB_STOP_NODES: {"nodes"},
                    Job.Type.LAB_START_NODES: {"nodes"},
                }.get(job.type, set())
                self.assertEqual(
                    set(job.payload) | optional, contract[job.type] | optional, job.type
                )
                if job.type == Job.Type.LAB_DEPLOY:
                    self.assertEqual(set(job.payload["network"]), {"outbound"})
        expected = set(contract) - {"volumes.remove"}
        self.assertEqual(seen, expected)


class ForceStopTests(LabTestCase):
    """Force stop."""

    def test_force_stop_while_deploying(self) -> None:
        """The start is cancelled, the lab stopped at once, a cleanup queued."""
        start = self.start()
        run_job(job_of(start, Job.Type.IMAGES_ENSURE), {"images": []})
        deploy = job_of(start, Job.Type.LAB_DEPLOY)
        claim_job(self.host, deploy.pk)
        operation = force_stop_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        start.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.assertTrue(self.lab.cleanup_pending)
        self.assertEqual(start.status, Operation.Status.CANCELLED)
        self.assertEqual(operation.kind, Operation.Kind.LAB_FORCE_STOP)
        self.assertEqual(operation.jobs.get().type, Job.Type.LAB_DESTROY)

        # The deploy the daemon holds is failed, so that the daemon stops it; its late
        # result is refused and changes nothing.
        from apps.operations.services import finish_job
        from apps.operations.services.jobs import JobConflict

        deploy.refresh_from_db()
        self.assertEqual(deploy.status, Job.Status.FAILED)
        self.assertEqual(deploy.error, "Cancelled by a force stop.")
        with self.assertRaises(JobConflict):
            finish_job(self.host, deploy.pk, Job.Status.SUCCEEDED, nodes_result(self.lab))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.assertEqual(self.lab.nodes.get(name="leaf1").container_id, "")

        # The host cleans up.
        run_job(operation.jobs.get(), {"leftovers": []})
        self.lab.refresh_from_db()
        self.assertFalse(self.lab.cleanup_pending)

    def test_force_stop_of_a_stuck_operation(self) -> None:
        """A running lab whose operation never ends (a provisioning step stuck on a node):
        force stop cancels it and fails the job the daemon holds.
        A provisioning asked by hand refuses Stop; an automatic run would be cancelled by it."""
        from apps.operations.services.operations import create_operation

        self.run_start()
        stuck = create_operation(
            Operation.Kind.TOOL_PROVISION,
            host=self.host,
            lab=self.lab,
            user=self.user,
            jobs=[(Job.Type.TOOL_PROVISION, {"steps": []})],
            options={"auto": False},
        )
        held = stuck.jobs.get()
        claim_job(self.host, held.pk)
        with self.assertRaises(LabBusy):
            stop_lab(self.lab, self.user)
        operation = force_stop_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        stuck.refresh_from_db()
        held.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.assertEqual(stuck.status, Operation.Status.CANCELLED)
        self.assertEqual(held.status, Job.Status.FAILED)
        self.assertEqual(held.error, "Cancelled by a force stop.")
        self.assertEqual(operation.jobs.get().type, Job.Type.LAB_DESTROY)

    def test_cleanup_waits_for_the_host(self) -> None:
        """Offline host: the lab is stopped, the cleanup waits; a start is busy meanwhile."""
        self.run_start()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        force_stop_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        with self.assertRaises(LabBusy):
            self.start()

    def test_failed_cleanup(self) -> None:
        """A failed cleanup keeps ``cleanup_pending``: the next start destroys first."""
        self.run_start()
        operation = force_stop_lab(self.lab, self.user)
        run_job(operation.jobs.get(), error="docker not answering")
        operation.refresh_from_db()
        self.assertIn("The cleanup failed", operation.log)
        self.lab.refresh_from_db()
        self.assertTrue(self.lab.cleanup_pending)
        self.assertEqual(self.start().jobs.first().type, Job.Type.LAB_DESTROY)

    def test_not_deployed(self) -> None:
        """A draft lab cannot be force stopped."""
        with self.assertRaises(LabActionRefused):
            force_stop_lab(self.lab, self.user)


class StopWhileDeployingTests(LabTestCase):
    """Stop while the start runs: the start is cancelled, the lab destroyed."""

    def deploying(self) -> tuple[Operation, Job]:
        """Return a start whose ``lab.deploy`` the daemon holds."""
        start = self.start()
        run_job(job_of(start, Job.Type.IMAGES_ENSURE), {"images": []})
        deploy = job_of(start, Job.Type.LAB_DEPLOY)
        claim_job(self.host, deploy.pk)
        return start, deploy

    def test_stop_cancels_the_start_and_destroys(self) -> None:
        """The held deploy fails, the start is cancelled, ``lab.destroy`` is queued."""
        start, deploy = self.deploying()
        operation = stop_lab(self.lab, self.user)
        self.lab.refresh_from_db()
        start.refresh_from_db()
        deploy.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        self.assertEqual(start.status, Operation.Status.CANCELLED)
        self.assertEqual(deploy.status, Job.Status.FAILED)
        self.assertEqual(operation.kind, Operation.Kind.LAB_STOP)
        self.assertEqual(operation.jobs.get().type, Job.Type.LAB_DESTROY)
        run_job(operation.jobs.get(), {"ok": True, "leftovers": []})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)

    def test_daemon_learns_it_from_the_heartbeat(self) -> None:
        """The deploy the daemon still runs is listed as stale; others are not."""
        from apps.operations.services import stale_job_ids

        _start, deploy = self.deploying()
        self.assertEqual(stale_job_ids(self.host, [deploy.pk]), [])
        stop_lab(self.lab, self.user)
        self.assertEqual(stale_job_ids(self.host, [deploy.pk]), [deploy.pk])

    def test_late_failure_of_the_cancelled_deploy_is_accepted(self) -> None:
        """The daemon posts the failure of the deploy it stopped: no conflict, lab unchanged."""
        from apps.operations.services import finish_job

        _start, deploy = self.deploying()
        stop_lab(self.lab, self.user)
        finish_job(self.host, deploy.pk, Job.Status.FAILED, {}, "stopped")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)


class ImageRemovalTests(LabTestCase):
    """An image used by a deployed lab of the host is not removed."""

    def test_refused_while_deployed(self) -> None:
        """Refused while the lab is running, allowed once it is stopped."""
        image = self.lab.nodes.first().template.default_image
        from apps.catalog.models import Image

        library = Image.objects.get(reference=image)
        self.run_start()
        with self.assertRaisesMessage(ImageTransferRefused, "used by deployed labs"):
            check_remove(library, self.host)
        run_job(stop_lab(self.lab, self.user).jobs.get(), {})
        check_remove(library, self.host)
