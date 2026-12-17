"""Stop and Start one node from the lab page and the map."""

from django.urls import reverse

from apps.hosts.models import Host
from apps.labs.tests.helpers import HTMX
from apps.labs.tests.test_lifecycle_views import LifecycleFixture, triggers
from apps.operations.models import Operation


class NodeStopStartViewTests(LifecycleFixture):
    """The dialogs, the POSTs and where the buttons show."""

    def held(self, name: str = "leaf1"):
        """Mark ``name`` stopped from NetStudio (its container exited) and return it."""
        node = self.lab.nodes.get(name=name)
        node.runtime_state, node.user_stopped = node.RuntimeState.EXITED, True
        node.save(update_fields=["runtime_state", "user_stopped"])
        return node

    def test_stop_dialog_and_post(self) -> None:
        """The dialog lists the running nodes; the POST queues the stop with the extraction."""
        self.answer(self.start())
        leaf1 = self.lab.nodes.get(name="leaf1")
        response = self.client.get(self.url("stop-node"), {"node": leaf1.pk}, **HTMX)
        self.assertContains(response, "Stop a node")
        self.assertContains(response, f'<option value="{leaf1.pk}" selected>leaf1</option>')
        response = self.client.post(
            self.url("stop-node"), {"node": leaf1.pk, "extract_configs": "on"}, **HTMX
        )
        self.assertIn("Stop requested for leaf1", triggers(response)["notify"]["message"])
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.NODE_STOP)
        self.assertEqual(operation.options["node"], "leaf1")
        response = self.client.post(self.url("stop-node"), {"node": "999999"}, **HTMX)
        self.assertEqual(response.status_code, 422)

    def test_stop_dialog_lists_running_nodes_only(self) -> None:
        """A stopped node is not offered; the host offline says why nothing stops."""
        self.answer(self.start())
        leaf1 = self.held()
        response = self.client.get(self.url("stop-node"), **HTMX)
        self.assertNotContains(response, f'value="{leaf1.pk}"')
        Host.objects.filter(pk=self.lab.host_id).update(status=Host.Status.OFFLINE)
        response = self.client.get(self.url("stop-node"), **HTMX)
        self.assertContains(response, 'id="stop-node-blocker"')

    def test_start_dialog_and_post(self) -> None:
        """The dialog lists the nodes stopped from NetStudio; the POST queues the start."""
        self.answer(self.start())
        leaf1 = self.held()
        response = self.client.get(self.url("start-node"), **HTMX)
        self.assertContains(response, f'<option value="{leaf1.pk}" selected>leaf1</option>')
        response = self.client.post(self.url("start-node"), {"node": leaf1.pk}, **HTMX)
        self.assertIn("Start requested for leaf1", triggers(response)["notify"]["message"])
        self.assertTrue(
            Operation.objects.filter(lab=self.lab, kind=Operation.Kind.NODE_START).exists()
        )

    def test_start_dialog_without_a_stopped_node(self) -> None:
        """No node stopped from NetStudio: the dialog says a crashed node is restarted."""
        self.answer(self.start(), leaf1="exited")
        response = self.client.get(self.url("start-node"), **HTMX)
        self.assertContains(response, 'id="start-node-blocker"')
        self.assertContains(response, "a node that stopped on its own is restarted")

    def test_read_only_user_cannot_stop(self) -> None:
        """Bob reads the lab: no stop."""
        self.answer(self.start())
        self.client.force_login(self.bob)
        leaf1 = self.lab.nodes.get(name="leaf1")
        response = self.client.post(self.url("stop-node"), {"node": leaf1.pk}, **HTMX)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.NODE_STOP).exists())

    def test_buttons_follow_the_node(self) -> None:
        """Nodes tab and map panel: Stop on a running node, Start on a stopped one."""
        self.answer(self.start())
        leaf1 = self.lab.nodes.get(name="leaf1")
        panel = reverse("labs:map-panel", args=[self.lab.pk])
        response = self.client.get(panel, {"device": f"node-{leaf1.pk}"}, **HTMX)
        self.assertContains(response, 'data-action="map-stop"')
        self.assertNotContains(response, 'data-action="map-start"')
        self.held()
        response = self.client.get(panel, {"device": f"node-{leaf1.pk}"}, **HTMX)
        self.assertContains(response, 'data-action="map-start"')
        self.assertNotContains(response, 'data-action="map-restart"')
        response = self.client.get(
            self.url("detail") + "?tab=nodes", **{**HTMX, "HTTP_HX_TARGET": "tab-content"}
        )
        self.assertContains(response, 'data-action="start-node"')

    def test_restart_dialog_of_a_stopped_node(self) -> None:
        """A node stopped from NetStudio is not said to have lost its links."""
        self.answer(self.start())
        leaf1 = self.held()
        response = self.client.get(self.url("restart-node"), {"node": leaf1.pk}, **HTMX)
        self.assertNotContains(response, 'id="restart-exited"')
