"""Actions on several nodes at once (the bar of the Nodes tab) through REST and MCP: the
service the page calls, ``LabLifecycle.nodes_action``, with its checks."""

from apps.api.tests.fixtures import ApiFixture
from apps.operations.models import Operation


class NodesActionTests(ApiFixture):
    """``POST /labs/<id>/node-actions`` and the tool ``act_on_nodes`` on the running lab."""

    def setUp(self) -> None:
        """The two-router lab, started."""
        super().setUp()
        self.run_start()
        self.path = self.lab_path("/node-actions")

    def test_rest_stop_and_restart(self) -> None:
        """One operation for every node named; restart queues one job per node."""
        stopped = self.api("carol").post(
            self.path, {"action": "stop", "nodes": ["leaf1", "spine1"], "extract_configs": False}
        )
        self.assertEqual(stopped.status_code, 202, stopped.content)
        operation = Operation.objects.get(pk=stopped.json()["operation"]["id"])
        self.assertEqual(operation.kind, Operation.Kind.NODE_STOP)
        self.assertEqual(operation.options["nodes"], ["leaf1", "spine1"])
        operation.finish(Operation.Status.SUCCEEDED, "")
        restarted = self.api().post(self.path, {"action": "restart", "nodes": ["spine1"]})
        self.assertEqual(restarted.status_code, 202, restarted.content)
        self.assertEqual(restarted.json()["operation"]["kind"], "node_restart")

    def test_mcp_extract(self) -> None:
        """The tool queues the extraction of the routers named, with the comment."""
        result = self.mcp().tool(
            "act_on_nodes", lab_id=self.lab.pk, action="extract", nodes=["spine1"], comment="c"
        )
        self.assertFalse(result["isError"], result)
        operation = Operation.objects.get(pk=result["structuredContent"]["operation"]["id"])
        self.assertEqual(operation.kind, Operation.Kind.CONFIG_EXTRACT)
        self.assertEqual(
            (operation.options["nodes"], operation.options["comment"]), (["spine1"], "c")
        )

    def test_refusals(self) -> None:
        """A read share, a read token and a stranger are refused; nothing is queued."""
        body = {"action": "restart", "nodes": ["spine1"]}
        self.assertEqual(self.api("bob").post(self.path, body).status_code, 403)
        self.assertEqual(self.api("reader").post(self.path, body).status_code, 403)
        self.assertEqual(self.api("sam").post(self.path, body).status_code, 404)
        tool = self.mcp("bob").tool("act_on_nodes", lab_id=self.lab.pk, **body)
        self.assertEqual(tool["structuredContent"]["error"]["code"], "lab_read_only")
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_RESTART).exists())

    def test_errors(self) -> None:
        """No node, an unknown node, an unknown action, a bad time limit, a node the action
        does not apply to."""
        cases = (
            ({"action": "restart", "nodes": []}, 400),
            ({"action": "restart", "nodes": ["ghost"]}, 404),
            ({"action": "boom", "nodes": ["spine1"]}, 400),
            ({"action": "run", "nodes": ["spine1"], "commands": "show", "timeout": 7}, 400),
            ({"action": "start", "nodes": ["spine1"]}, 409),
        )
        before = Operation.objects.count()
        for body, status in cases:
            with self.subTest(body=body):
                self.assertEqual(self.api().post(self.path, body).status_code, status)
        self.assertEqual(Operation.objects.count(), before)
