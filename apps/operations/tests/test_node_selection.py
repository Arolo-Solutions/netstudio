"""Actions on several nodes, the selection of the Nodes tab:
Stop, Start, Restart, Extract and Run command."""

import json

from apps.core import crypto
from apps.labs.models import Node
from apps.operations.config_results import FAILED_OPTION
from apps.operations.exec_results import log_node_exec
from apps.operations.models import Job, Operation
from apps.operations.services import labs
from apps.operations.services.activity import result_badge
from apps.operations.services.deploy_files import SEALED_PAYLOAD, daemon_payload
from apps.operations.services.labs import LabActionRefused
from apps.operations.services.node_exec import clean_commands, outputs, run_blocker, run_command
from apps.operations.services.notify import end_message
from apps.operations.services.reads import strip_ansi
from apps.operations.tests.test_labs import LabTestCase, job_of


class SelectionTests(LabTestCase):
    """One operation for every selected node, with the jobs of the action on one node."""

    def nodes(self, *names: str) -> list[Node]:
        return list(self.lab.nodes.select_related("template").filter(name__in=names))

    def test_stop_nodes_is_one_stop_with_every_node(self) -> None:
        self.run_start()
        operation = labs.stop_nodes(self.lab, self.nodes("spine1", "leaf1"), self.user)
        self.assertEqual(operation.kind, Operation.Kind.NODE_STOP)
        self.assertEqual(
            operation.options, {"nodes": ["leaf1", "spine1"], "extract_configs": False}
        )
        self.assertEqual(
            job_of(operation, Job.Type.LAB_STOP_NODES).payload,
            {"name": "dc-fabric", "nodes": ["leaf1", "spine1"]},
        )

    def test_stop_nodes_extracts_those_that_extract(self) -> None:
        self.run_start()
        operation = labs.stop_nodes(
            self.lab, self.nodes("spine1", "leaf1"), self.user, extract_configs=True
        )
        extracting = sorted(
            n.name for n in self.nodes("spine1", "leaf1") if n.template.config_extraction
        )
        types = list(operation.jobs.order_by("sequence").values_list("type", flat=True))
        if extracting:
            self.assertEqual(types[0], Job.Type.CONFIG_SAVE)
            self.assertEqual(job_of(operation, Job.Type.CONFIG_SAVE).payload["nodes"], extracting)
        else:
            self.assertNotIn(Job.Type.CONFIG_SAVE, types)

    def test_stop_nodes_refuses_a_node_that_does_not_run(self) -> None:
        self.run_start(leaf1="exited")
        with self.assertRaisesMessage(LabActionRefused, "leaf1 is exited"):
            labs.stop_nodes(self.lab, self.nodes("spine1", "leaf1"), self.user)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_STOP).exists())

    def test_empty_or_foreign_selection(self) -> None:
        self.run_start()
        with self.assertRaisesMessage(LabActionRefused, "Select at least one node."):
            labs.restart_nodes(self.lab, [], self.user)

    def test_restart_nodes_one_job_each_then_inspect(self) -> None:
        self.run_start()
        operation = labs.restart_nodes(self.lab, self.nodes("spine1", "leaf1"), self.user)
        self.assertEqual(operation.kind, Operation.Kind.NODE_RESTART)
        jobs = list(operation.jobs.order_by("sequence"))
        self.assertEqual(
            [(job.type, job.payload.get("node")) for job in jobs],
            [
                (Job.Type.NODE_RESTART, "leaf1"),
                (Job.Type.NODE_RESTART, "spine1"),
                (Job.Type.LAB_INSPECT, None),
            ],
        )

    def test_one_node_keeps_the_title_of_one(self) -> None:
        self.run_start()
        operation = labs.restart_nodes(self.lab, self.nodes("leaf1"), self.user)
        self.assertEqual(operation.options, {"node": "leaf1"})

    def test_start_nodes_needs_nodes_stopped_from_netstudio(self) -> None:
        self.run_start()
        with self.assertRaisesMessage(LabActionRefused, "was not stopped from NetStudio"):
            labs.start_nodes(self.lab, self.nodes("leaf1"), self.user)
        self.lab.nodes.filter(name__in=["leaf1", "spine1"]).update(
            runtime_state=Node.RuntimeState.EXITED, user_stopped=True
        )
        operation = labs.start_nodes(self.lab, self.nodes("spine1", "leaf1"), self.user)
        self.assertEqual(operation.kind, Operation.Kind.NODE_START)
        self.assertEqual(operation.options, {"nodes": ["leaf1", "spine1"]})

    def test_extract_the_selected_nodes(self) -> None:
        self.run_start()
        chosen = self.nodes("spine1", "leaf1")
        extracting = sorted(n.name for n in chosen if n.template.config_extraction)
        if not extracting:
            with self.assertRaisesMessage(LabActionRefused, "None of the selected nodes extracts"):
                labs.extract_configs(self.lab, self.user, nodes=chosen)
            return
        operation = labs.extract_configs(self.lab, self.user, nodes=chosen, comment="before")
        self.assertEqual(job_of(operation, Job.Type.CONFIG_SAVE).payload["nodes"], extracting)

    def test_a_second_action_waits(self) -> None:
        self.run_start()
        labs.restart_nodes(self.lab, self.nodes("leaf1"), self.user)
        with self.assertRaises(labs.LabBusy):
            labs.restart_nodes(self.lab, self.nodes("spine1"), self.user)


class RunCommandTests(LabTestCase):
    """``node.exec``: SSH for routers with the node login sealed, a shell for apps."""

    def setUp(self) -> None:
        super().setUp()
        self.run_start()
        for node in self.lab.nodes.all():
            node.credentials_username = "admin"
            node.credentials_password = "S3cret-pass"
            node.container_id = f"id-{node.name}"
            node.save()

    def nodes(self) -> list[Node]:
        return list(self.lab.nodes.select_related("template").order_by("name"))

    def test_payload_seals_the_logins(self) -> None:
        operation = run_command(
            self.lab, self.nodes(), self.user, "show version\n\n show ip route ", 30
        )
        self.assertEqual(operation.kind, Operation.Kind.NODE_EXEC)
        job = job_of(operation, Job.Type.NODE_EXEC)
        self.assertEqual(job.payload["commands"], ["show version", "show ip route"])
        self.assertEqual(job.payload["timeout_seconds"], 30)
        self.assertNotIn("S3cret-pass", json.dumps(job.payload))
        self.assertIn(SEALED_PAYLOAD, job.payload)
        opened = daemon_payload(job.payload)
        leaf = next(item for item in opened["nodes"] if item["node"] == "leaf1")
        self.assertEqual(leaf["method"], "ssh")
        self.assertEqual(
            (leaf["username"], leaf["password"], leaf["port"]), ("admin", "S3cret-pass", 22)
        )
        self.assertEqual(leaf["container"], "clab-dc-fabric-leaf1")
        self.assertEqual(leaf["container_id"], "id-leaf1")
        self.assertIn("S3cret-pass", opened["mask"])
        self.assertEqual(operation.options["nodes"], ["leaf1", "spine1"])
        operation.refresh_from_db()
        self.assertIn("$ show version", operation.log)
        self.assertEqual(crypto.decrypt(job.payload[SEALED_PAYLOAD]).count("S3cret-pass"), 3)

    def test_refusals(self) -> None:
        with self.assertRaisesMessage(LabActionRefused, "Type a command."):
            run_command(self.lab, self.nodes(), self.user, "  \n ", 60)
        with self.assertRaisesMessage(LabActionRefused, "Pick a time limit"):
            run_command(self.lab, self.nodes(), self.user, "show version", 7)
        with self.assertRaisesMessage(LabActionRefused, "20 commands at most"):
            clean_commands("\n".join(["x"] * 21))
        with self.assertRaisesMessage(LabActionRefused, "control character"):
            clean_commands("show \x1b[A")
        self.lab.nodes.filter(name="leaf1").update(runtime_state=Node.RuntimeState.EXITED)
        with self.assertRaisesMessage(LabActionRefused, "leaf1 is not running."):
            run_command(self.lab, self.nodes(), self.user, "show version", 60)

    def test_blocker_needs_a_login_and_the_management_network(self) -> None:
        leaf = self.lab.nodes.select_related("template").get(name="leaf1")
        self.assertEqual(run_blocker(self.lab, leaf), "")
        leaf.mgmt_on = False
        self.assertIn("not on the management network", run_blocker(self.lab, leaf))

    def test_result_logged_and_summed_up(self) -> None:
        operation = run_command(self.lab, self.nodes(), self.user, "show version", 60)
        job = job_of(operation, Job.Type.NODE_EXEC)
        job.result = {
            "nodes": [
                {
                    "node": "leaf1",
                    "ok": True,
                    "output": "\x1b[32mSR Linux\x1b[0m",
                    "error": "",
                    "seconds": 1.234,
                },
                {"node": "spine1", "ok": False, "output": "", "error": "timed out", "seconds": 60},
                "junk",
            ]
        }
        answers = outputs(job)
        self.assertEqual([a.node for a in answers], ["leaf1", "spine1"])
        self.assertEqual(answers[0].output, "SR Linux")
        self.assertEqual(answers[0].seconds, 1.2)
        log_node_exec(job)
        operation.refresh_from_db()
        self.assertEqual(operation.summary, "1 of 2 failed: spine1")
        self.assertIn("leaf1: done in 1.2 s.", operation.log)
        self.assertIn("spine1: failed after 60.0 s: timed out.", operation.log)
        self.assertEqual(strip_ansi("ok"), "ok")
        # Some nodes failed: the run goes on to succeed, told "Partly failed" (as an
        # extraction), the end notice a warning.
        self.assertTrue(operation.is_active)
        self.assertEqual(operation.options[FAILED_OPTION], {"spine1": "timed out"})
        operation.finish(Operation.Status.SUCCEEDED)
        self.assertEqual(result_badge(operation), ("badge--amber", "Partly failed"))
        self.assertEqual(end_message(operation)[1], "warning")

    def test_every_node_failed_fails_the_run(self) -> None:
        """The command failed on every node: the operation fails, Activity says Failed."""
        operation = run_command(self.lab, self.nodes(), self.user, "show version", 60)
        job = job_of(operation, Job.Type.NODE_EXEC)
        job.result = {
            "nodes": [
                {"node": "leaf1", "ok": False, "error": "connection refused", "seconds": 1},
                {"node": "spine1", "ok": False, "error": "", "seconds": 60},
            ]
        }
        log_node_exec(job)
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertEqual(operation.summary, "2 of 2 failed: leaf1, spine1")
        self.assertEqual(
            operation.options[FAILED_OPTION], {"leaf1": "connection refused", "spine1": "no answer"}
        )
        self.assertEqual(result_badge(operation), ("badge--rose", "Failed"))
        self.assertEqual(end_message(operation)[1], "error")

    def test_every_node_answered(self) -> None:
        """No failure: a plain success, no failed nodes kept."""
        operation = run_command(self.lab, self.nodes(), self.user, "show version", 60)
        job = job_of(operation, Job.Type.NODE_EXEC)
        job.result = {"nodes": [{"node": "leaf1", "ok": True, "output": "x", "seconds": 1}]}
        log_node_exec(job)
        operation.refresh_from_db()
        self.assertNotIn(FAILED_OPTION, operation.options)
        operation.finish(Operation.Status.SUCCEEDED)
        self.assertEqual(result_badge(operation), ("badge--green", "Success"))


class RunCommandApiTests(RunCommandTests):
    """``POST /labs/<id>/exec`` and the MCP tool ``node_exec``."""

    def test_rest_and_mcp(self) -> None:
        from django.utils import timezone

        from apps.api.tests.helpers import ApiClient, McpClient, make_token

        api = ApiClient(make_token(self.user, name="agent"))
        bad = api.post(f"labs/{self.lab.pk}/exec", {"nodes": ["leaf1"], "commands": 3})
        self.assertEqual(bad.status_code, 400, bad.content)
        ghost = api.post(f"labs/{self.lab.pk}/exec", {"nodes": ["ghost"], "commands": ["x"]})
        self.assertEqual(ghost.status_code, 404, ghost.content)
        started = api.post(
            f"labs/{self.lab.pk}/exec",
            {"nodes": ["leaf1"], "commands": ["show version"], "timeout": 30},
        )
        self.assertEqual(started.status_code, 202, started.content)
        operation = Operation.objects.get(pk=started.json()["operation"]["id"])
        self.assertEqual(operation.api_token_name, "agent")
        self.assertNotIn("S3cret-pass", started.content.decode())
        job = job_of(operation, Job.Type.NODE_EXEC)
        Job.objects.filter(pk=job.pk).update(
            status=Job.Status.SUCCEEDED,
            result={"nodes": [{"node": "leaf1", "ok": True, "output": "SR Linux", "seconds": 1}]},
        )
        Operation.objects.filter(pk=operation.pk).update(
            status=Operation.Status.SUCCEEDED, finished_at=timezone.now()
        )
        mcp = McpClient(make_token(self.user, name="agent-mcp"))
        done = mcp.tool("wait_operation", operation_id=operation.pk, timeout=0)
        self.assertEqual(
            done["structuredContent"]["outputs"],
            [{"node": "leaf1", "ok": True, "output": "SR Linux", "error": "", "seconds": 1.0}],
        )
        from apps.labs.models import LabShare
        from apps.labs.tests.helpers import make_user

        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        peek = McpClient(make_token(reader, name="reader-mcp"))
        seen = peek.tool("wait_operation", operation_id=operation.pk, timeout=0)
        self.assertNotIn("outputs", seen["structuredContent"], "only the user who ran it")
        bad = api.post(
            f"labs/{self.lab.pk}/exec", {"nodes": ["leaf1"], "commands": ["x"], "timeout": 7}
        )
        self.assertEqual(bad.status_code, 400, bad.content)
        again = mcp.tool(
            "node_exec", lab_id=self.lab.pk, nodes=["leaf1"], commands="show version", wait=0
        )
        self.assertFalse(again.get("isError"), again)
        self.assertTrue(again["structuredContent"]["timed_out"])
        self.assertNotIn("outputs", again["structuredContent"], "pending: no outputs yet")
        busy = mcp.tool("node_exec", lab_id=self.lab.pk, nodes=["leaf1"], commands="x", wait=0)
        self.assertTrue(busy["isError"], "the lab is held by the running command")
