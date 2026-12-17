"""Extract now (``config_extract``) and boot with the saved configuration."""

import base64

from django.core.exceptions import PermissionDenied

from apps.hosts.models import Host
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.services.configs import set_startup
from apps.labs.tests.helpers import make_user
from apps.operations.models import Job, Operation
from apps.operations.services import (
    LabActionRefused,
    LabBusy,
    extract_configs,
    restart_node,
    start_lab,
    stop_lab,
)
from apps.operations.services.activity import operation_title, result_badge
from apps.operations.services.notify import end_message
from apps.operations.tests.test_labs import LabTestCase, files_of, job_of, run_job


def saved(*items: tuple[str, str]) -> dict:
    """Return a ``config.save`` result: ``(name, text)`` saved, ``(name, "!error")`` failed."""
    nodes = []
    for name, text in items:
        if text.startswith("!"):
            nodes.append({"name": name, "error": text[1:]})
        else:
            nodes.append({"name": name, "content": base64.b64encode(text.encode()).decode()})
    return {"nodes": nodes}


class ExtractTests(LabTestCase):
    """``extract_configs``: checks, the job, the versions of origin ``manual``."""

    def test_extract_all(self) -> None:
        """Every node that extracts, with the comment; the lab keeps running."""
        self.run_start()
        operation = extract_configs(self.lab, self.user, comment="  BGP OK ")
        self.assertEqual(operation.kind, Operation.Kind.CONFIG_EXTRACT)
        save = operation.jobs.get()
        self.assertEqual(save.type, Job.Type.CONFIG_SAVE)
        self.assertEqual(save.payload, {"lab": "dc-fabric", "nodes": ["leaf1", "spine1"]})
        run_job(save, saved(("leaf1", "hostname leaf1\n"), ("spine1", "hostname spine1\n")))
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        config = NodeConfig.objects.get(node__name="spine1")
        self.assertEqual(
            (config.version, config.origin, config.comment, config.created_by),
            (1, NodeConfig.Origin.MANUAL, "BGP OK", self.user),
        )
        self.assertEqual(config.content, "hostname spine1\n")
        self.assertIn("Configuration of leaf1 saved as v1.", operation.log)
        self.assertEqual(operation_title(operation), "Configuration extraction: leaf1, spine1")

    def test_extract_one_node(self) -> None:
        """One node: only it is asked for; an unchanged configuration adds no version."""
        self.run_start()
        spine = self.lab.nodes.get(name="spine1")
        for _ in range(2):
            operation = extract_configs(self.lab, self.user, node=spine)
            save = operation.jobs.get()
            self.assertEqual(save.payload["nodes"], ["spine1"])
            run_job(save, saved(("spine1", "hostname spine1\n")))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertIn("Configuration of spine1 unchanged (v1).", operation.log)
        self.assertEqual(spine.configs.count(), 1)
        self.assertEqual(spine.configs.get().comment, "")

    def test_one_node_fails(self) -> None:
        """A node that fails does not block the other; the title names it."""
        self.run_start(leaf1="exited")
        operation = extract_configs(self.lab, self.user)
        run_job(operation.jobs.get(), saved(("leaf1", "!not running"), ("spine1", "x\n")))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(operation.options["extract_failed"], {"leaf1": "not running"})
        self.assertIn("Extraction failed for leaf1: not running", operation.log)
        self.assertEqual(
            operation_title(operation),
            "Configuration extraction: leaf1, spine1, no configuration from leaf1",
        )
        # The end notification (shell poll) puts the failed node after the verb; a warning, as
        # the activity shows it "Partly failed".
        self.assertEqual(
            end_message(operation),
            (
                f"{self.lab.name}: Configuration extraction: leaf1, spine1 done, "
                "no configuration from leaf1",
                "warning",
            ),
        )
        self.assertEqual(result_badge(operation), ("badge--amber", "Partly failed"))
        self.assertTrue(NodeConfig.objects.filter(node__name="spine1").exists())

    def test_every_node_fails(self) -> None:
        """Nothing extracted: the operation fails with the errors."""
        self.run_start()
        spine = self.lab.nodes.get(name="spine1")
        operation = extract_configs(self.lab, self.user, node=spine)
        run_job(operation.jobs.get(), saved(("spine1", "!container exited")))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertEqual(operation.summary, "No configuration extracted (spine1: container exited)")
        message, status = end_message(operation)
        self.assertEqual(status, "error")
        self.assertIn("container exited", message)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_job_fails(self) -> None:
        """A daemon error fails the operation; the lab keeps running."""
        self.run_start()
        operation = extract_configs(self.lab, self.user)
        run_job(operation.jobs.get(), error="containerlab save failed")
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertFalse(NodeConfig.objects.exists())

    def test_refused_when_not_running(self) -> None:
        """A draft lab has nothing to extract."""
        with self.assertRaisesMessage(LabActionRefused, "cannot extract configurations"):
            extract_configs(self.lab, self.user)

    def test_refused_when_busy(self) -> None:
        """Another lab operation in progress."""
        self.run_start()
        restart_node(self.lab, self.lab.nodes.get(name="leaf1"), self.user)
        with self.assertRaises(LabBusy):
            extract_configs(self.lab, self.user)

    def test_refused_when_host_offline(self) -> None:
        """The daemon must be online."""
        self.run_start()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaisesMessage(LabActionRefused, "is offline"):
            extract_configs(self.lab, self.user)

    def test_refused_without_write_access(self) -> None:
        """Read access is not enough."""
        self.run_start()
        with self.assertRaises(PermissionDenied):
            extract_configs(self.lab, make_user("bob"))

    def test_refused_for_a_node_that_does_not_extract(self) -> None:
        """A node whose template does not extract, or a node of another lab."""
        self.run_start()
        spine = self.lab.nodes.get(name="spine1")
        spine.template.config_extraction = False
        spine.template.save()
        with self.assertRaisesMessage(LabActionRefused, "no configuration to extract"):
            extract_configs(self.lab, self.user, node=spine)
        with self.assertRaisesMessage(LabActionRefused, "no router or firewall"):
            extract_configs(self.lab, self.user)
        other = Node(lab_id=0, name="x", template=spine.template)
        with self.assertRaisesMessage(LabActionRefused, "not a node of"):
            extract_configs(self.lab, self.user, node=other)


class BootWithSavedConfigTests(LabTestCase):
    """Stop with extraction, start: each node boots with what was extracted."""

    def stop_with_extraction(self, spine: str, leaf: str) -> None:
        """Stop the running lab, extracting ``spine`` and ``leaf`` as configurations."""
        operation = stop_lab(self.lab, self.user, extract_configs=True)
        run_job(operation.jobs.get(), saved(("leaf1", leaf), ("spine1", spine)))
        run_job(job_of(operation, Job.Type.LAB_DESTROY), {"leftovers": []})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)

    def deploy_files(self) -> dict[str, str]:
        """Start the lab and return the startup files of its ``lab.deploy``."""
        operation = start_lab(self.lab, self.user)
        deploy = job_of(operation, Job.Type.LAB_DEPLOY)
        operation.refresh_from_db()
        self.assertIn("(saved)", operation.log)
        files = files_of(deploy.payload)
        for path in files:
            self.assertIn(f"startup-config: {path}", deploy.payload["yaml"])
        return files

    def test_start_after_stop_uses_the_extracted_configuration(self) -> None:
        """Latest saved version (the default) after a stop with extraction."""
        self.run_start()
        self.stop_with_extraction("set / system name host-name new-spine\n", "leaf v1\n")
        files = self.deploy_files()
        self.assertEqual(files["configs/spine1.cfg"], "set / system name host-name new-spine\n")
        self.assertEqual(files["configs/leaf1.cfg"], "leaf v1\n")

    def test_chosen_version_and_template_default(self) -> None:
        """A chosen older version, and a node back to its template default."""
        self.run_start()
        self.stop_with_extraction("spine v1\n", "leaf v1\n")
        self.run_start()
        self.stop_with_extraction("spine v2\n", "leaf v2\n")
        spine = self.lab.nodes.get(name="spine1")
        leaf = self.lab.nodes.get(name="leaf1")
        set_startup(spine, Node.StartupChoice.VERSION, spine.configs.get(version=1))
        set_startup(leaf, Node.StartupChoice.TEMPLATE)
        files = self.deploy_files()
        self.assertEqual(files["configs/spine1.cfg"], "spine v1\n")
        self.assertNotIn("configs/leaf1.cfg", files)
