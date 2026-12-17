"""Delete a lab without its host (``forget``) through REST and MCP, as the Delete dialog does
when the host is not online."""

from apps.api.tests.fixtures import ApiFixture
from apps.hosts.models import Host
from apps.labs.models import Lab
from apps.operations.models import Operation


class DeleteForgetTests(ApiFixture):
    """``DELETE /labs/<id>?forget=1`` and ``delete_lab`` with ``forget``."""

    def stop_with_leftovers(self) -> None:
        """Start the lab, stop it (its folder stays on the host), then take the host offline."""
        operation = self.run_start()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)

    def test_rest_forget(self) -> None:
        """Without forget the deletion waits for the host; with it the lab goes at once."""
        self.stop_with_leftovers()
        refused = self.api("carol").delete(self.lab_path("?forget=1"))
        self.assertEqual(refused.json()["error"]["code"], "lab_admin_only")
        waiting = self.api().delete(self.lab_path())
        self.assertEqual(waiting.status_code, 202, waiting.content)
        self.assertFalse(waiting.json()["deleted"])
        response = self.api().delete(self.lab_path("?forget=1"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["deleted"])
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_forget_refused_on_an_online_host(self) -> None:
        """An online host cleans up itself: forget is refused (409), the lab stays."""
        response = self.api().delete(self.lab_path("?forget=1"))
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "refused")
        self.assertTrue(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_mcp_forget(self) -> None:
        """The tool takes forget; a read token is refused before it runs."""
        self.stop_with_leftovers()
        refused = self.mcp("reader").tool("delete_lab", lab_id=self.lab.pk, forget=True)
        self.assertEqual(refused["structuredContent"]["error"]["code"], "read_only_token")
        result = self.mcp().tool("delete_lab", lab_id=self.lab.pk, forget=True)
        self.assertFalse(result["isError"], result)
        self.assertTrue(result["structuredContent"]["deleted"])
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())
