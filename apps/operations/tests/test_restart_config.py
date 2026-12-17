"""A node restart applies the configuration the node boots with."""

import base64
import hashlib

from django.urls import reverse

from apps.catalog.models import Template
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.services.boot_files import deployed_config, restart_config
from apps.labs.services.configs import add_version
from apps.labs.tests.helpers import HTMX, make_lab
from apps.operations.models import Job
from apps.operations.services import restart_node
from apps.operations.tests.test_labs import LabTestCase, files_of, job_of, run_job

ORIGIN = NodeConfig.Origin
N9KV_FILE = "clab-dc-fabric/leaf1/config/startup-config.cfg"


class RestartConfigTests(LabTestCase):
    """leaf1 boots with saved versions; its template is switched kind by kind."""

    def setUp(self) -> None:
        """leaf1 has v1 before the start; the lab runs."""
        super().setUp()
        self.leaf = self.lab.nodes.get(name="leaf1")
        self.set_kind(Template.Kind.CISCO_N9KV)
        add_version(self.leaf, b"hostname leaf1 v1\n", ORIGIN.UPLOAD, self.user)
        self.run_start()
        self.leaf.refresh_from_db()

    def set_kind(self, kind: str) -> None:
        """Give the template of leaf1 (and spine1) ``kind``."""
        Template.objects.filter(pk=self.leaf.template_id).update(kind=kind)
        self.leaf = Node.objects.select_related("template").get(pk=self.leaf.pk)

    def restart(self) -> Job:
        """Restart leaf1 and return its ``node.restart`` job."""
        return job_of(restart_node(self.lab, self.leaf, self.user), Job.Type.NODE_RESTART)

    def test_deploy_records_the_startup_file(self) -> None:
        """The deploy result records the sha256 and the version of what it wrote."""
        digest = hashlib.sha256(b"hostname leaf1 v1\n").hexdigest()
        self.assertEqual(self.leaf.deployed_config_sha256, digest)
        self.assertEqual(self.leaf.deployed_config_version, 1)
        self.assertIsNotNone(self.leaf.deployed_config_at)
        spine = self.lab.nodes.get(name="spine1")
        self.assertEqual((spine.deployed_config_sha256, spine.deployed_config_version), ("", None))
        self.assertEqual(deployed_config(self.leaf).label, "v1")

    def test_unchanged_restart_has_no_files(self) -> None:
        """Same version as at the deploy: the payload is the one of before."""
        self.assertEqual(self.restart().payload, {"lab": "dc-fabric", "node": "leaf1"})

    def test_changed_restart_writes_the_new_version(self) -> None:
        """v2 since the deploy: the payload carries configs/ (escaped) and the boot copy."""
        add_version(self.leaf, b"hostname ${HOST} v2\n", ORIGIN.UPLOAD, self.user)
        job = self.restart()
        self.assertEqual(
            files_of(job.payload),
            {"configs/leaf1.cfg": "hostname $${HOST} v2\n", N9KV_FILE: "hostname ${HOST} v2\n"},
        )
        job.operation.refresh_from_db()
        log = job.operation.log
        self.assertIn("leaf1 boots with v2, the host has v1: written before the restart.", log)
        node = {"name": "leaf1", "container_id": "c-new", "state": "running", "mgmt_ipv4": ""}
        run_job(job, {"node": node})
        self.leaf.refresh_from_db()
        self.assertEqual(self.leaf.deployed_config_version, 2)
        run_job(job_of(job.operation, Job.Type.LAB_INSPECT), {"nodes": [node]})
        self.lab.refresh_from_db()
        self.assertNotIn("files", self.restart().payload)

    def test_kind_by_kind(self) -> None:
        """Where each kind reads its file at boot, or why it applies at the next start only."""
        add_version(self.leaf, b'{"system": {}}\n', ORIGIN.UPLOAD, self.user)
        cases = {
            Template.Kind.ARISTA_CEOS: "clab-dc-fabric/leaf1/flash/startup-config",
            Template.Kind.NOKIA_SRLINUX: "clab-dc-fabric/leaf1/config/config.json",
            Template.Kind.JUNIPER_CRPD: "clab-dc-fabric/leaf1/config/juniper.conf",
            Template.Kind.FORTINET_FORTIGATE: "clab-dc-fabric/leaf1/config/startup-config.cfg",
            Template.Kind.MIKROTIK_ROS: "clab-dc-fabric/leaf1/ftpboot/config.auto.rsc",
        }
        for kind, path in cases.items():
            self.set_kind(kind)
            config = restart_config(self.leaf, "dc-fabric")
            self.assertEqual([item["path"] for item in config.files][1:], [path], kind)
        self.set_kind(Template.Kind.CISCO_XRD)
        config = restart_config(self.leaf, "dc-fabric")
        self.assertEqual(config.files, [])
        self.assertIn("first-boot.cfg", config.not_applied)
        self.set_kind(Template.Kind.GENERIC_VM)
        config = restart_config(self.leaf, "dc-fabric")
        self.assertEqual(config.files, [])
        self.assertEqual(
            config.not_applied, "a generic VM node reads no startup configuration file at boot"
        )
        self.assertEqual(config.warning, "")
        self.set_kind(Template.Kind.NOKIA_SRLINUX)
        add_version(self.leaf, b"set / system name host-name leaf1\n", ORIGIN.UPLOAD, self.user)
        config = restart_config(self.leaf, "dc-fabric")
        self.assertEqual(config.files, [])
        self.assertIn("CLI startup configuration of SR Linux", config.not_applied)

    def test_routeros_writes_its_ftp_file_without_warning(self) -> None:
        """RouterOS gets its file over FTP at boot: the restart writes it there, and a
        non-ASCII version warns of nothing (the FortiGate, typed on the console, does)."""
        add_version(
            self.leaf, "/system identity set name=leaf1-\u00e9 v2\n".encode(), ORIGIN.UPLOAD
        )
        self.set_kind(Template.Kind.MIKROTIK_ROS)
        config = restart_config(self.leaf, "dc-fabric")
        self.assertEqual(
            files_of({"files": config.files}),
            {
                "configs/leaf1.cfg": "/system identity set name=leaf1-\u00e9 v2\n",
                "clab-dc-fabric/leaf1/ftpboot/config.auto.rsc": (
                    "/system identity set name=leaf1-\u00e9 v2\n"
                ),
            },
        )
        self.assertEqual(config.warning, "")
        self.set_kind(Template.Kind.FORTINET_FORTIGATE)
        self.assertIn("non-ASCII", restart_config(self.leaf, "dc-fabric").warning)

    def test_deployed_before_the_record(self) -> None:
        """A lab started before the record: what its last lab.deploy payload wrote."""
        Node.objects.filter(pk=self.leaf.pk).update(deployed_config_at=None)
        self.leaf.refresh_from_db()
        deployed = deployed_config(self.leaf)
        self.assertEqual((deployed.known, deployed.version), (True, 1))
        self.assertNotIn("files", self.restart().payload)

    def test_never_deployed(self) -> None:
        """No record and no deploy: unknown, nothing is written."""
        other = make_lab(self.user, self.host, name="other")
        node = Node.objects.create(
            lab=other, template=self.leaf.template, name="r1", cpu=1, memory_mb=1
        )
        add_version(node, b"hostname r1\n", ORIGIN.UPLOAD, self.user)
        config = restart_config(node, "other")
        self.assertEqual((config.changed, config.files), (True, []))
        self.assertIn("does not know", config.not_applied)

    def test_dialog(self) -> None:
        """The dialog says what the node boots with and whether the restart writes it."""
        self.client.force_login(self.user)
        url = reverse("labs:restart-node", args=[self.lab.pk]) + f"?node={self.leaf.pk}"
        response = self.client.get(url, **HTMX)
        self.assertContains(response, "leaf1 boots with v1, the startup configuration written")
        add_version(self.leaf, "! leaf1 — v2\n".encode(), ORIGIN.UPLOAD, self.user)
        response = self.client.get(url, **HTMX)
        self.assertContains(response, "The host has v1, written at the last start.")
        self.assertContains(response, 'id="restart-ascii"')
        self.set_kind(Template.Kind.CISCO_XRD)
        response = self.client.get(url, **HTMX)
        self.assertContains(response, "V2 applies at the next start only")
        self.assertEqual(self.lab.state, Lab.State.RUNNING)


class RestartPayloadBase64Tests(LabTestCase):
    """The files of the payload are base64 like those of ``lab.deploy``."""

    def test_base64(self) -> None:
        """Both files decode to bytes."""
        leaf = self.lab.nodes.get(name="leaf1")
        Template.objects.filter(pk=leaf.template_id).update(kind=Template.Kind.ARISTA_CEOS)
        self.run_start()
        add_version(leaf, b"hostname leaf1\n", ORIGIN.UPLOAD, self.user)
        job = job_of(restart_node(self.lab, leaf, self.user), Job.Type.NODE_RESTART)
        for item in job.payload["files"]:
            self.assertEqual(base64.b64decode(item["content"]), b"hostname leaf1\n")
