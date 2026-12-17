"""The bar of actions on the nodes selected in the Nodes tab."""

from apps.labs.models import Node
from apps.labs.tests.helpers import HTMX
from apps.labs.tests.test_lifecycle_views import TAB, LifecycleFixture, triggers
from apps.operations.models import Job, Operation


class NodesBarTests(LifecycleFixture):
    """The checkboxes and the bar, the dialogs, the posts and the outputs of Run command."""

    def setUp(self) -> None:
        super().setUp()
        self.answer(self.start())
        self.leaf = self.lab.nodes.get(name="leaf1")
        self.spine = self.lab.nodes.get(name="spine1")
        for node in (self.leaf, self.spine):
            node.credentials_username = "admin"
            node.credentials_password = "S3cret-pass"
            node.save()

    def dialog(self, action: str, *nodes: Node):
        query = "&".join(f"node={node.pk}" for node in nodes)
        return self.client.get(f"{self.url('nodes-action')}?action={action}&{query}", **HTMX)

    def test_tab_has_the_bar_for_write_access_on_a_deployed_lab(self) -> None:
        html = self.client.get(self.url("detail") + "?tab=nodes", **TAB).content.decode()
        self.assertIn('id="lab-nodes-select"', html)
        self.assertIn('id="nodes-all"', html)
        self.assertIn(f'name="node" value="{self.leaf.pk}" aria-label="Select leaf1"', html)
        for action in ("start", "stop", "restart", "run", "extract"):
            self.assertIn(
                f'data-action="nodes-{action}" disabled title="Select one or more nodes first"',
                html,
            )
        self.client.force_login(self.bob)  # read access
        html = self.client.get(self.url("detail") + "?tab=nodes", **TAB).content.decode()
        self.assertNotIn('id="lab-nodes-select"', html)

    def test_dialog_lists_what_applies_and_what_is_left_out(self) -> None:
        Node.objects.filter(pk=self.leaf.pk).update(runtime_state=Node.RuntimeState.EXITED)
        response = self.dialog("stop", self.leaf, self.spine)
        self.assertContains(response, 'id="m-nodes-action"')
        self.assertContains(response, "Stop 1 node")
        self.assertContains(response, f'<input type="hidden" name="node" value="{self.spine.pk}">')
        self.assertNotContains(
            response, f'<input type="hidden" name="node" value="{self.leaf.pk}">'
        )
        self.assertContains(response, '<span class="ns-mono">leaf1</span> (exited)')

    def test_dialog_without_a_node_that_applies(self) -> None:
        response = self.dialog("start", self.leaf)
        self.assertContains(response, 'id="nodes-action-none"')
        self.assertContains(response, 'data-action="nodes-start" disabled')

    def test_dialog_blocked_while_an_operation_runs(self) -> None:
        self.client.post(
            self.url("nodes-action"), {"action": "restart", "node": [self.leaf.pk]}, **HTMX
        )
        response = self.dialog("restart", self.spine)
        self.assertContains(response, "An operation is in progress on this lab")

    def test_restart_cancels_an_automatic_run(self) -> None:
        """ "Enable management services" after a start: Start, Stop and Restart cancel it,
        Extract waits."""
        services = Operation.objects.create(
            kind=Operation.Kind.SERVICES_ENABLE,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.RUNNING,
        )
        for action in ("start", "stop", "restart"):
            with self.subTest(action=action):
                dialog = self.dialog(action, self.spine)
                self.assertNotContains(dialog, "An operation is in progress")
        self.assertContains(self.dialog("extract", self.spine), "An operation is in progress")
        self.client.post(
            self.url("nodes-action"), {"action": "restart", "node": [self.spine.pk]}, **HTMX
        )
        services.refresh_from_db()
        self.assertEqual(services.status, Operation.Status.CANCELLED)
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.NODE_RESTART).exists())

    def test_stop_cancels_an_automatic_run(self) -> None:
        services = Operation.objects.create(
            kind=Operation.Kind.SERVICES_ENABLE,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.RUNNING,
        )
        self.client.post(
            self.url("nodes-action"), {"action": "stop", "node": [self.spine.pk]}, **HTMX
        )
        services.refresh_from_db()
        self.assertEqual(services.status, Operation.Status.CANCELLED)
        self.assertEqual(services.summary, "Cancelled by a stop of spine1.")
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.NODE_STOP).exists())

    def test_stop_posts_one_operation(self) -> None:
        response = self.client.post(
            self.url("nodes-action"),
            {"action": "stop", "node": [self.leaf.pk, self.spine.pk]},
            **HTMX,
        )
        self.assertIn("lab-action", triggers(response))
        operation = Operation.objects.get(kind=Operation.Kind.NODE_STOP)
        self.assertEqual(operation.options["nodes"], ["leaf1", "spine1"])

    def test_refusal_is_a_toast(self) -> None:
        Node.objects.filter(pk=self.leaf.pk).update(runtime_state=Node.RuntimeState.EXITED)
        response = self.client.post(
            self.url("nodes-action"), {"action": "stop", "node": [self.leaf.pk]}, **HTMX
        )
        self.assertIn("leaf1 is exited", response["HX-Trigger"])
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_STOP).exists())

    def test_run_command_shows_the_outputs(self) -> None:
        response = self.client.post(
            self.url("nodes-action"),
            {
                "action": "run",
                "node": [self.leaf.pk, self.spine.pk],
                "commands": "show version",
                "timeout": "60",
            },
            **HTMX,
        )
        self.assertContains(response, 'id="nodes-run-pending"')
        operation = Operation.objects.get(kind=Operation.Kind.NODE_EXEC)
        run_url = self.url("nodes-run", operation.pk)
        self.assertContains(response, f'hx-get="{run_url}"')
        job = operation.jobs.get(type=Job.Type.NODE_EXEC)
        job.status = Job.Status.SUCCEEDED
        job.result = {
            "nodes": [
                {
                    "node": "leaf1",
                    "ok": True,
                    "output": "SR Linux 25.7",
                    "error": "",
                    "seconds": 1.5,
                },
                {"node": "spine1", "ok": False, "output": "", "error": "timed out", "seconds": 60},
            ]
        }
        job.save()
        response = self.client.get(run_url, **HTMX)
        self.assertContains(response, 'id="nodes-run-results"')
        self.assertContains(response, "SR Linux 25.7")
        self.assertContains(response, '<span class="badge--rose">Failed</span>')
        self.assertContains(response, "timed out")
        # Another user does not see it.
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(run_url, **HTMX).status_code, 404)

    def test_run_command_refused_stays_in_the_dialog(self) -> None:
        response = self.client.post(
            self.url("nodes-action"),
            {"action": "run", "node": [self.leaf.pk], "commands": " ", "timeout": "60"},
            **HTMX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Type a command.", status_code=422)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_EXEC).exists())

    def test_bad_time_limit_is_a_form_error(self) -> None:
        """A time limit that is not one of the choices is refused by the check the API uses,
        shown in the dialog (422), not turned into 0."""
        response = self.client.post(
            self.url("nodes-action"),
            {"action": "run", "node": [self.leaf.pk], "commands": "show version", "timeout": "x"},
            **HTMX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "timeout must be one of 30, 60, 120, 300", status_code=422)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_EXEC).exists())

    def test_read_access_cannot_act(self) -> None:
        self.client.force_login(self.bob)
        response = self.client.post(
            self.url("nodes-action"), {"action": "restart", "node": [self.leaf.pk]}, **HTMX
        )
        self.assertIn(response.status_code, (403, 404))
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_RESTART).exists())
