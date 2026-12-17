"""Extract configurations from the lab page: dialog, Extract now, entry points."""

from django.contrib.messages import get_messages

from apps.hosts.models import Host
from apps.labs.models import NodeConfig
from apps.labs.tests.helpers import HTMX
from apps.labs.tests.test_lifecycle_views import TAB, LifecycleFixture, triggers
from apps.operations.models import Operation
from apps.operations.services import restart_node
from apps.operations.tests.test_extract import saved
from apps.operations.tests.test_labs import run_job


class ExtractViewTests(LifecycleFixture):
    """``POST /labs/<id>/configs/extract`` and its dialog."""

    def operation(self) -> Operation:
        """Return the extraction queued on the lab."""
        return Operation.objects.get(lab=self.lab, kind=Operation.Kind.CONFIG_EXTRACT)

    def test_dialog(self) -> None:
        """Comment field; a node that is not running is named; directly, the lab page."""
        self.run_start(leaf1="exited")
        response = self.client.get(self.url("configs-extract"), **HTMX)
        self.assertContains(response, 'id="m-extract"')
        self.assertContains(response, "Extract configurations</h5>")
        self.assertContains(response, 'name="comment"')
        self.assertContains(response, "<b>leaf1 will be skipped</b>")
        self.assertContains(response, "The other nodes are extracted")
        self.assertNotContains(response, 'id="extract-blocker"')
        self.assertRedirects(self.client.get(self.url("configs-extract")), self.url("detail"))

    def test_dialog_of_one_node(self) -> None:
        """``?node=`` (map context menu): the dialog of that node, posting it."""
        self.run_start()
        spine = self.lab.nodes.get(name="spine1")
        response = self.client.get(self.url("configs-extract"), {"node": spine.pk}, **HTMX)
        self.assertContains(response, "Extract the configuration of spine1</h5>")
        self.assertContains(response, f'name="node" value="{spine.pk}"')
        self.assertNotContains(response, "will be skipped")

    def test_dialog_blockers(self) -> None:
        """Not running, host offline, busy: said up front, Extract disabled."""
        response = self.client.get(self.url("configs-extract"), **HTMX)
        self.assertContains(response, "only a running lab extracts")
        self.assertContains(response, 'type="submit" disabled>')
        self.run_start()
        restart_node(self.lab, self.lab.nodes.get(name="leaf1"), self.user)
        response = self.client.get(self.url("configs-extract"), **HTMX)
        self.assertContains(response, "An operation is in progress")
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        response = self.client.get(self.url("configs-extract"), **HTMX)
        self.assertContains(response, "Host lab-host-1 is offline")

    def test_extract_all(self) -> None:
        """Every node with the comment; toast, dialog closed, page reloaded."""
        self.run_start()
        response = self.client.post(self.url("configs-extract"), {"comment": "BGP OK"}, **HTMX)
        events = triggers(response)
        self.assertEqual(events["notify"]["message"], "Extraction started for 2 nodes")
        self.assertIn("lab-action", events)
        operation = self.operation()
        self.assertEqual(operation.options["comment"], "BGP OK")
        run_job(operation.jobs.get(), saved(("leaf1", "l\n"), ("spine1", "s\n")))
        self.assertEqual(
            set(NodeConfig.objects.values_list("origin", "comment")), {("manual", "BGP OK")}
        )

    def test_extract_now(self) -> None:
        """One node, no dialog (Extract now, node table, map panel)."""
        self.run_start()
        spine = self.lab.nodes.get(name="spine1")
        response = self.client.post(self.url("configs-extract"), {"node": spine.pk}, **HTMX)
        self.assertEqual(triggers(response)["notify"]["message"], "Extraction started for spine1")
        self.assertEqual(self.operation().jobs.get().payload["nodes"], ["spine1"])

    def test_refused(self) -> None:
        """Not running, or a node of another lab: an error toast; full page: a message."""
        response = self.client.post(self.url("configs-extract"), **HTMX)
        notify = triggers(response)["notify"]
        self.assertEqual(notify["status"], "error")
        self.assertIn("cannot extract configurations", notify["message"])
        self.run_start()
        response = self.client.post(self.url("configs-extract"), {"node": "999999"})
        self.assertRedirects(response, self.url("detail"))
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Choose a node of the lab."])
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.CONFIG_EXTRACT).exists())

    def test_read_only_gets_403(self) -> None:
        """Bob reads the lab: no dialog, no extraction."""
        self.run_start()
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.url("configs-extract"), **HTMX).status_code, 403)
        self.assertEqual(self.client.post(self.url("configs-extract"), **HTMX).status_code, 403)

    def test_extract_ends_with_a_notification(self) -> None:
        """The end of the extraction is told on the lab page, with the failed nodes."""
        self.run_start()
        self.client.post(self.url("configs-extract"), **HTMX)
        operation = self.operation()
        run_job(operation.jobs.get(), saved(("leaf1", "!not running"), ("spine1", "s\n")))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        response = self.client.get(self.url("live"), {"watch": operation.pk}, **HTMX)
        self.assertEqual(
            triggers(response)["notify"]["message"],
            "dc-fabric: Configuration extraction: leaf1, spine1 done, no configuration from leaf1",
        )


class ExtractButtonTests(LifecycleFixture):
    """The Extract buttons are there while the lab runs, and absent otherwise."""

    def test_stopped_lab(self) -> None:
        """Draft lab: no Extract button at all on the Configurations tab (none greyed out), no
        menu entry."""
        response = self.client.get(self.url("detail"), {"tab": "configs"}, **TAB)
        for text in (
            'data-action="extract-all"',
            'data-action="extract-now"',
            "extract-all-disabled",
            "Extract all configurations",
            "Extract now",
            "Only a running or degraded lab extracts configurations",
        ):
            self.assertNotContains(response, text)

    def test_running_lab(self) -> None:
        """Running: Extract all, Extract now, the node table icon and the More menu entry."""
        self.run_start()
        response = self.client.get(self.url("detail"), {"tab": "configs"}, **TAB)
        self.assertContains(response, 'data-action="extract-all"')
        self.assertContains(response, 'data-action="extract-now"')
        response = self.client.get(self.url("detail"), {"tab": "nodes"}, **TAB)
        self.assertContains(response, 'data-action="extract-node"', count=2)
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'data-action="extract-menu"')
        # After Extract now the tab reloads with the whole query: the node shown stays
        # (it went back to the first node).
        reload = "hx-vals='js:...Object.fromEntries(new URLSearchParams(location.search))'"
        self.assertContains(page, reload)

    def test_busy_lab(self) -> None:
        """An operation in progress: no Extract button (none greyed out)."""
        self.run_start()
        restart_node(self.lab, self.lab.nodes.get(name="leaf1"), self.user)
        response = self.client.get(self.url("detail"), {"tab": "configs"}, **TAB)
        self.assertNotContains(response, "Wait for the operation in progress to end")
        self.assertNotContains(response, 'data-action="extract-all"')
        self.assertNotContains(response, 'data-action="extract-now"')

    def test_node_without_extraction(self) -> None:
        """A lab whose nodes do not extract has no menu entry."""
        self.run_start()
        for node in self.lab.nodes.select_related("template"):
            node.template.config_extraction = False
            node.template.save()
        page = self.client.get(self.url("detail"))
        self.assertNotContains(page, "Extract all configurations")

    def test_read_only_has_no_button(self) -> None:
        """Bob reads the lab: no Extract action."""
        self.run_start()
        self.client.force_login(self.bob)
        response = self.client.get(self.url("detail"), {"tab": "configs"}, **TAB)
        self.assertNotContains(response, "Extract all configurations")
        self.assertNotContains(response, "Extract now")
