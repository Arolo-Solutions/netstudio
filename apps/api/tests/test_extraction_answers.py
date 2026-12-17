"""Continue and cancel an operation that waits after a failed extraction, through REST and MCP:
a stop, pause or Apply now started by an agent must not wait for a click in the page."""

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import Lab
from apps.operations.models import Job, Operation
from apps.operations.services import stop_lab
from apps.operations.tests.test_labs import run_job
from apps.operations.tests.test_redeploy import save_result


class ExtractionAnswerTests(ApiFixture):
    """``POST /labs/<id>/continue|cancel`` and the tools ``continue_lab``, ``cancel_lab``."""

    def waiting(self) -> Operation:
        """Start the lab, then stop it with an extraction that fails for leaf1."""
        self.run_start()
        operation = stop_lab(self.lab, self.user, extract_configs=True)
        save = operation.jobs.get(type=Job.Type.CONFIG_SAVE)
        run_job(save, save_result(leaf1=None, spine1="hostname spine1\n"))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.WAITING_USER)
        return operation

    def test_rest_continue(self) -> None:
        """Continue queues the stop job; the operation goes on."""
        operation = self.waiting()
        response = self.api("carol").post(self.lab_path("/continue"))
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["operation"]["id"], operation.pk)
        self.assertTrue(operation.jobs.filter(type=Job.Type.LAB_DESTROY).exists())

    def test_rest_cancel(self) -> None:
        """Cancel ends the operation: the lab keeps running."""
        operation = self.waiting()
        response = self.api().post(self.lab_path("/cancel"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["operation"]["status"], "cancelled")
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.CANCELLED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_rest_refusals(self) -> None:
        """A reader gets 403, a read token 403, a stranger 404, nothing waiting 409."""
        self.assertEqual(self.api().post(self.lab_path("/continue")).status_code, 409)
        self.assertEqual(
            self.api().post(self.lab_path("/cancel")).json()["error"]["code"], "refused"
        )
        self.waiting()
        for action in ("continue", "cancel"):
            with self.subTest(action=action):
                path = self.lab_path(f"/{action}")
                self.assertEqual(self.api("bob").post(path).status_code, 403)
                self.assertEqual(self.api("reader").post(path).status_code, 403)
                self.assertEqual(self.api("sam").post(path).status_code, 404)

    def test_mcp_tools(self) -> None:
        """continue_lab goes on; cancel_lab is refused for a reader and when nothing waits."""
        operation = self.waiting()
        refused = self.mcp("bob").tool("cancel_lab", lab_id=self.lab.pk)
        self.assertTrue(refused["isError"])
        self.assertTrue(self.mcp("reader").tool("continue_lab", lab_id=self.lab.pk)["isError"])
        result = self.mcp().tool("continue_lab", lab_id=self.lab.pk)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["operation"]["id"], operation.pk)
        again = self.mcp().tool("cancel_lab", lab_id=self.lab.pk)
        self.assertTrue(again["isError"])
        self.assertEqual(again["structuredContent"]["error"]["code"], "refused")
