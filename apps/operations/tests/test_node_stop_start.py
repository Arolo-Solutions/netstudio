"""Stop and Start one node of a running lab."""

from datetime import timedelta

from django.utils import timezone

from apps.daemonapi.payloads import InventoryContainer, InventoryLab
from apps.hosts.models import Host
from apps.labs.models import Lab, Node
from apps.labs.services.readiness import ready_summary
from apps.operations.drift import check_lab
from apps.operations.models import Job, Operation
from apps.operations.services import (
    LabActionRefused,
    next_job,
    pause_lab,
    resume_lab,
    start_node,
    stop_node,
)
from apps.operations.tests.test_labs import LabTestCase, job_of, nodes_result, run_job


class NodeStopStartTests(LabTestCase):
    """The node is ``user_stopped`` while its container is exited, the lab stays running."""

    def stop(self, name: str = "leaf1", **kwargs) -> Operation:
        """Stop ``name`` and run its jobs: the container exited, the lab inspected."""
        node = self.lab.nodes.get(name=name)
        operation = stop_node(self.lab, node, self.user, **kwargs)
        run_job(
            job_of(operation, Job.Type.LAB_STOP_NODES), nodes_result(self.lab, **{name: "exited"})
        )
        run_job(job_of(operation, Job.Type.LAB_INSPECT), nodes_result(self.lab, **{name: "exited"}))
        return operation

    def test_stop_queues_the_node_only(self) -> None:
        """``lab.stop_nodes`` with the node, then ``lab.inspect``; nothing changes at once."""
        self.run_start()
        leaf = self.lab.nodes.get(name="leaf1")
        operation = stop_node(self.lab, leaf, self.user)
        self.assertEqual(operation.kind, Operation.Kind.NODE_STOP)
        self.assertEqual(operation.options, {"node": "leaf1", "extract_configs": False})
        self.assertEqual(
            list(operation.jobs.order_by("sequence").values_list("type", flat=True)),
            [Job.Type.LAB_STOP_NODES, Job.Type.LAB_INSPECT],
        )
        self.assertEqual(
            job_of(operation, Job.Type.LAB_STOP_NODES).payload,
            {"name": "dc-fabric", "nodes": ["leaf1"]},
        )
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_stop_extracts_first_when_asked(self) -> None:
        """ "Save its configuration before stopping": ``config.save`` of the node first."""
        self.run_start()
        leaf = self.lab.nodes.select_related("template").get(name="leaf1")
        operation = stop_node(self.lab, leaf, self.user, extract_configs=True)
        types = list(operation.jobs.order_by("sequence").values_list("type", flat=True))
        if leaf.template.config_extraction:
            self.assertEqual(types[0], Job.Type.CONFIG_SAVE)
            self.assertEqual(
                job_of(operation, Job.Type.CONFIG_SAVE).payload,
                {"lab": "dc-fabric", "nodes": ["leaf1"]},
            )
        else:
            self.assertNotIn(Job.Type.CONFIG_SAVE, types)

    def test_failed_extraction_of_the_node_keeps_it_running(self) -> None:
        """The daemon reports the node failed inside a job that succeeded: no stop."""
        self.run_start()
        leaf = self.lab.nodes.select_related("template").get(name="leaf1")
        self.assertTrue(leaf.template.config_extraction)
        operation = stop_node(self.lab, leaf, self.user, extract_configs=True)
        save = job_of(operation, Job.Type.CONFIG_SAVE)
        run_job(save, {"nodes": [{"name": "leaf1", "error": "cli timed out"}]})
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("leaf1", operation.summary)
        self.assertIn("cli timed out", operation.summary)
        self.assertIsNone(next_job(self.host), "lab.stop_nodes is never handed out")
        leaf.refresh_from_db()
        self.assertEqual(leaf.runtime_state, Node.RuntimeState.RUNNING)
        self.assertFalse(leaf.user_stopped)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_stopped_node_keeps_the_lab_running(self) -> None:
        """The stop marks the node; the inspect and the inventory keep the lab running."""
        self.run_start()
        operation = self.stop()
        leaf = self.lab.nodes.get(name="leaf1")
        self.assertTrue(leaf.user_stopped)
        self.assertTrue(leaf.is_held_stopped)
        self.assertFalse(leaf.is_down)
        self.assertEqual(leaf.display_state, "stopped")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        operation.refresh_from_db()
        self.assertIn("Stopped from NetStudio: leaf1.", operation.log)
        # The next inventory of the host: still running, no drift.
        check_lab(self.lab, _inventory(self.lab, leaf1="exited"))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertFalse(
            Operation.objects.filter(lab=self.lab, kind=Operation.Kind.STATE_REFRESH).exists()
        )

    def test_a_crash_is_still_degraded(self) -> None:
        """A node that exits on its own (not stopped from NetStudio) degrades the lab."""
        self.run_start()
        check_lab(self.lab, _inventory(self.lab, leaf1="exited"))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DEGRADED)

    def test_stop_refusals(self) -> None:
        """Only a running node of a running or degraded lab, on an online host, stops."""
        self.run_start()
        self.stop()
        leaf = self.lab.nodes.get(name="leaf1")
        with self.assertRaisesMessage(LabActionRefused, "leaf1 is exited: only a running node"):
            stop_node(self.lab, leaf, self.user)
        spine = self.lab.nodes.get(name="spine1")
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaisesMessage(LabActionRefused, "cannot stop spine1"):
            stop_node(self.lab, spine, self.user)

    def test_start_is_the_restart_job(self) -> None:
        """Start queues ``node.restart`` as ``node_start``; running again clears the mark."""
        self.run_start()
        self.stop()
        leaf = self.lab.nodes.get(name="leaf1")
        operation = start_node(self.lab, leaf, self.user)
        self.assertEqual(operation.kind, Operation.Kind.NODE_START)
        restart = job_of(operation, Job.Type.NODE_RESTART)
        self.assertEqual(restart.payload, {"lab": "dc-fabric", "node": "leaf1"})
        node = {"name": "leaf1", "container_id": "c-leaf1", "state": "running", "mgmt_ipv4": ""}
        run_job(restart, {"node": node})
        run_job(job_of(operation, Job.Type.LAB_INSPECT), nodes_result(self.lab))
        leaf.refresh_from_db()
        self.assertFalse(leaf.user_stopped)
        self.assertEqual(leaf.runtime_state, Node.RuntimeState.RUNNING)

    def test_start_refused_for_a_crashed_node(self) -> None:
        """A node that exited on its own is restarted, not started."""
        self.run_start(leaf1="exited")
        leaf = self.lab.nodes.get(name="leaf1")
        with self.assertRaisesMessage(LabActionRefused, "was not stopped from NetStudio"):
            start_node(self.lab, leaf, self.user)

    def test_resume_keeps_the_stopped_node_stopped(self) -> None:
        """Pause then Resume: ``lab.start_nodes`` lists the other nodes only."""
        self.run_start()
        self.stop()
        run_job(pause_lab(self.lab, self.user).jobs.get(), nodes_result(self.lab, "exited"))
        resume = resume_lab(self.lab, self.user)
        start = job_of(resume, Job.Type.LAB_START_NODES)
        others = sorted(set(self.lab.nodes.values_list("name", flat=True)) - {"leaf1"})
        self.assertEqual(start.payload, {"name": "dc-fabric", "nodes": others})
        run_job(start, nodes_result(self.lab, leaf1="exited"))
        run_job(job_of(resume, Job.Type.LAB_INSPECT), nodes_result(self.lab, leaf1="exited"))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertTrue(self.lab.nodes.get(name="leaf1").user_stopped)

    def test_resume_with_every_node_stopped(self) -> None:
        """Every node stopped from NetStudio: the resume starts none of them."""
        self.run_start()
        self.lab.nodes.update(user_stopped=True)
        run_job(pause_lab(self.lab, self.user).jobs.get(), nodes_result(self.lab, "exited"))
        resume = resume_lab(self.lab, self.user)
        self.assertEqual(list(resume.jobs.values_list("type", flat=True)), [Job.Type.LAB_INSPECT])

    def test_a_deploy_clears_the_mark(self) -> None:
        """A node reported running again (a deploy, a start by hand) is no longer stopped."""
        self.run_start()
        self.stop()
        check_lab(self.lab, _inventory(self.lab))
        self.assertFalse(self.lab.nodes.get(name="leaf1").user_stopped)

    def test_ready_summary_names_the_stopped_node(self) -> None:
        """The lab head counts the running nodes and names the stopped one."""
        self.run_start()
        self.stop()
        summary = ready_summary(self.lab)
        self.assertEqual(summary["stopped"], ["leaf1"])
        self.assertEqual(summary["total"], self.lab.nodes.count() - 1)


def _inventory(lab: Lab, **states: str) -> InventoryLab:
    """Return the inventory item of ``lab``: every node running unless ``states`` says.

    The operations of the lab are aged past the grace time, during which the inventory leaves
    a lab alone.
    """
    Operation.objects.filter(lab=lab).update(finished_at=timezone.now() - timedelta(hours=1))
    containers = tuple(
        InventoryContainer(
            id=f"c-{node['name']}",
            name=f"clab-dc-fabric-{node['name']}",
            state=node["state"],
            lab="dc-fabric",
            node=node["name"],
        )
        for node in nodes_result(lab, **states)["nodes"]
    )
    return InventoryLab(
        name="dc-fabric", lab_id=lab.pk, network="", subnet="", containers=containers
    )
