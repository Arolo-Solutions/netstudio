"""Functions the pages had and the API lacked, now in REST and MCP on the same services: clear a
volume, compare and zip configurations, refresh a host, the Activity listing, lab metrics."""

import io
import zipfile

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import NodeVolume
from apps.labs.services.topology import save_topology
from apps.labs.tests.test_manage_views import app_topology
from apps.operations.models import Operation


class VolumeClearTests(ApiFixture):
    """``POST /labs/<id>/volumes/<vid>/clear`` and ``clear_volume``."""

    def setUp(self) -> None:
        """An app with a volume that exists on the host."""
        super().setUp()
        save_topology(self.lab, app_topology(), self.user, self.lab.topology_version)
        self.volume = self.lab.volumes.get()
        NodeVolume.objects.filter(pk=self.volume.pk).update(created_on_host_at=self.lab.created_at)

    def test_rest_clear(self) -> None:
        """Write access queues the clear; a reader is refused; a second clear is a conflict."""
        path = self.lab_path(f"/volumes/{self.volume.pk}/clear")
        self.assertEqual(self.api("bob").post(path).status_code, 403)
        self.assertEqual(self.api("reader").post(path).status_code, 403)
        response = self.api("carol").post(path)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["operation"]["kind"], Operation.Kind.VOLUME_CLEAR)
        self.volume.refresh_from_db()
        self.assertEqual(self.volume.status, NodeVolume.Status.CLEAR_PENDING)
        again = self.api().post(path)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.api().post(self.lab_path("/volumes/999999/clear")).status_code, 404)

    def test_mcp_clear(self) -> None:
        """The tool queues the same operation; a reader gets an error."""
        refused = self.mcp("bob").tool("clear_volume", lab_id=self.lab.pk, volume_id=self.volume.pk)
        self.assertTrue(refused["isError"])
        result = self.mcp().tool("clear_volume", lab_id=self.lab.pk, volume_id=self.volume.pk)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["operation"]["kind"], "volume_clear")


class ConfigDiffZipTests(ApiFixture):
    """``GET .../configs/diff``, ``GET .../configs/zip`` and ``diff_configs``."""

    def upload(self, content: str) -> int:
        """Save ``content`` as the next version of spine1; return its number."""
        response = self.api().post(self.lab_path("/nodes/spine1/configs"), {"content": content})
        self.assertIn(response.status_code, (200, 201), response.content)
        return response.json()["config"]["version"]

    def test_rest_diff(self) -> None:
        """By default the latest against the one before; a reader may read it."""
        first = self.upload("hostname spine1\n")
        second = self.upload("hostname spine1\nntp server 10.0.0.1\n")
        response = self.api("bob").get(self.lab_path("/nodes/spine1/configs/diff"))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual((data["old"]["version"], data["new"]["version"]), (first, second))
        self.assertIn("+ntp server 10.0.0.1", data["diff"])
        reverse = (
            self.api()
            .get(self.lab_path("/nodes/spine1/configs/diff"), old=second, new=first)
            .json()
        )
        self.assertIn("-ntp server 10.0.0.1", reverse["diff"])
        self.assertEqual(
            self.api("sam").get(self.lab_path("/nodes/spine1/configs/diff")).status_code, 404
        )

    def test_diff_errors(self) -> None:
        """One version only: nothing to compare (404); a bad version is a 400."""
        self.upload("hostname spine1\n")
        response = self.api().get(self.lab_path("/nodes/spine1/configs/diff"))
        self.assertEqual(response.status_code, 404)
        bad = self.api().get(self.lab_path("/nodes/spine1/configs/diff"), old="x")
        self.assertEqual(bad.status_code, 400)

    def test_mcp_diff(self) -> None:
        """The tool gives the same answer as REST."""
        self.upload("hostname spine1\n")
        self.upload("hostname spine1-new\n")
        result = self.mcp("bob").tool("diff_configs", lab_id=self.lab.pk, node="spine1")
        rest = self.api("bob").get(self.lab_path("/nodes/spine1/configs/diff")).json()
        self.assertEqual(result["structuredContent"], rest)
        missing = self.mcp("sam").tool("diff_configs", lab_id=self.lab.pk, node="spine1")
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")

    def test_rest_zip(self) -> None:
        """The latest version of each node, as the Download all button; read access."""
        self.upload("hostname spine1\n")
        self.upload("hostname spine1 v2\n")
        response = self.api("bob").get(self.lab_path("/configs/zip"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn(f"{self.lab.name}-configs.zip", response["Content-Disposition"])
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        self.assertEqual(archive.read("configs/spine1.cfg").decode(), "hostname spine1 v2\n")
        self.assertEqual(self.api("sam").get(self.lab_path("/configs/zip")).status_code, 404)


class HostRefreshTests(ApiFixture):
    """``POST /hosts/<id>/refresh`` and ``refresh_host`` (administrators)."""

    def test_rest_refresh(self) -> None:
        """An administrator queues a host check; a second one reuses it; others are refused."""
        path = f"hosts/{self.host.pk}/refresh"
        self.assertEqual(self.api().post(path).json()["error"]["code"], "admin_only")
        response = self.api("root").post(path)
        self.assertEqual(response.status_code, 202, response.content)
        operation = response.json()["operation"]
        self.assertEqual(operation["kind"], Operation.Kind.HOST_CHECK)
        self.assertEqual(self.api("root").post(path).json()["operation"]["id"], operation["id"])
        self.assertEqual(self.api("root").post("hosts/999999/refresh").status_code, 404)

    def test_mcp_refresh(self) -> None:
        """The tool for an administrator; a lab user gets an error."""
        self.assertTrue(self.mcp().tool("refresh_host", host_id=self.host.pk)["isError"])
        result = self.mcp("root").tool("refresh_host", host_id=self.host.pk)
        self.assertEqual(result["structuredContent"]["operation"]["kind"], "host_check")


class ActivityTests(ApiFixture):
    """``GET /operations`` and ``list_operations`` (administrators)."""

    def test_rest_activity(self) -> None:
        """The operations of every lab, filtered as the page; a lab user is refused."""
        self.start()
        self.api("root").post(f"hosts/{self.host.pk}/refresh")
        self.assertEqual(self.api().get("operations").status_code, 403)
        page = self.api("root").get("operations").json()
        self.assertEqual(page["count"], Operation.objects.count())
        kinds = {row["kind"] for row in page["results"]}
        self.assertTrue({"lab_start", "host_check"} <= kinds)
        labs = self.api("root").get("operations", target="lab").json()
        lab_kinds = [row["kind"] for row in labs["results"]]
        self.assertIn("lab_start", lab_kinds)
        self.assertNotIn("host_check", lab_kinds)
        self.assertEqual(self.api("root").get("operations", page_size=500).status_code, 400)

    def test_mcp_activity(self) -> None:
        """The tool pages the same rows; a lab user gets admin_only."""
        self.start()
        refused = self.mcp().tool("list_operations")
        self.assertEqual(refused["structuredContent"]["error"]["code"], "admin_only")
        result = self.mcp("root").tool("list_operations", target="lab")
        rest = self.api("root").get("operations", target="lab").json()
        self.assertEqual(result["structuredContent"]["results"], rest["results"])


class MetricsTests(ApiFixture):
    """``GET /labs/<id>/metrics`` and ``get_lab_metrics``."""

    def test_rest_metrics(self) -> None:
        """A reader gets the series of the range; a bad custom range is a 400."""
        response = self.api("bob").get(self.lab_path("/metrics"), range="24h")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["range"], "24h")
        for key in ("step", "from", "to", "cpu", "memory", "memory_limit", "nodes"):
            self.assertIn(key, data)
        bad = self.api().get(self.lab_path("/metrics"), range="custom", **{"from": "x"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.api("sam").get(self.lab_path("/metrics")).status_code, 404)

    def test_mcp_metrics(self) -> None:
        """The tool reads the same series; a stranger gets not found."""
        result = self.mcp("bob").tool("get_lab_metrics", lab_id=self.lab.pk, range="1h")
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["range"], "1h")
        missing = self.mcp("sam").tool("get_lab_metrics", lab_id=self.lab.pk)
        self.assertEqual(missing["structuredContent"]["error"]["code"], "not_found")
