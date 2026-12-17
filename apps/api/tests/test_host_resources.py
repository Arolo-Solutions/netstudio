"""Resources of a host in REST and MCP, on the services of the host page tabs: external
networks, images, orphan volumes and checks (administrators)."""

from django.utils import timezone

from apps.api.tests.fixtures import ApiFixture
from apps.catalog.models import Image
from apps.hosts.models import HostCheck, HostExternalNetwork, OrphanVolume
from apps.operations.models import Operation

NETWORK = {"docker_network": "clab-devmgmt", "subnet": "172.31.0.0/24", "gateway": "172.31.0.254"}


class HostNetworkTests(ApiFixture):
    """``/hosts/<id>/networks`` and the network tools."""

    def setUp(self) -> None:
        """The path of the networks of the host."""
        super().setUp()
        self.path = f"hosts/{self.host.pk}/networks"

    def test_add_change_remove(self) -> None:
        """Declare, change one field, list as the tool does, remove."""
        response = self.api("root").post(self.path, NETWORK)
        self.assertEqual(response.status_code, 201, response.content)
        network_id = response.json()["id"]
        self.assertEqual(response.json()["labs"], [])
        changed = self.api("root").patch(f"{self.path}/{network_id}", {"description": "core"})
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(changed.json()["subnet"], NETWORK["subnet"])
        listed = self.mcp("root").tool("list_host_networks", host_id=self.host.pk)
        self.assertEqual(listed["structuredContent"], self.api("root").get(self.path).json())
        self.assertEqual(listed["structuredContent"]["results"][0]["description"], "core")
        removed = self.mcp("root").tool(
            "remove_host_network", host_id=self.host.pk, network_id=network_id
        )
        self.assertEqual(removed["structuredContent"], {"removed": "clab-devmgmt"})
        self.assertFalse(HostExternalNetwork.objects.exists())

    def test_refused(self) -> None:
        """A lab user and a read token; an invalid subnet; a network in use."""
        self.assertEqual(self.api().get(self.path).status_code, 403)
        self.assertEqual(self.api().post(self.path, NETWORK).status_code, 403)
        root_reader = self.mcp("reader").tool("add_host_network", host_id=self.host.pk, **NETWORK)
        self.assertEqual(root_reader["structuredContent"]["error"]["code"], "read_only_token")
        bad = self.api("root").post(self.path, {**NETWORK, "subnet": "nope"})
        self.assertEqual(bad.status_code, 422)
        self.assertIn("subnet", bad.json()["error"]["details"]["fields"])
        network = HostExternalNetwork.objects.create(host=self.host, **NETWORK)
        self.lab.mgmt_external, self.lab.mgmt_subnet = network, network.subnet
        self.lab.save()
        renamed = self.api("root").patch(f"{self.path}/{network.pk}", {"docker_network": "other"})
        self.assertEqual(renamed.status_code, 422)
        in_use = self.api("root").delete(f"{self.path}/{network.pk}")
        self.assertEqual(in_use.status_code, 409)
        self.assertIn(self.lab.name, in_use.json()["error"]["message"])
        self.assertEqual(self.api("root").delete(f"{self.path}/999999").status_code, 404)


class HostImageTests(ApiFixture):
    """``/hosts/<id>/images`` and the image tools."""

    def test_list(self) -> None:
        """The library compared with the host, paged and filtered as the tool."""
        path = f"hosts/{self.host.pk}/images"
        self.assertEqual(self.api().get(path).status_code, 403)
        page = self.api("root").get(path, show="present").json()
        self.assertGreater(page["count"], 0)
        self.assertTrue(all(row["present"] for row in page["results"]))
        tool = self.mcp("root").tool("list_host_images", host_id=self.host.pk, show="present")
        self.assertEqual(tool["structuredContent"], page)
        self.assertEqual(self.api("root").get(path, show="x").status_code, 400)

    def test_push_and_remove(self) -> None:
        """A push without an archive is refused with the reason; a removal is queued."""
        image = Image.objects.filter(status=Image.Status.READY).first()
        path = f"hosts/{self.host.pk}/images"
        self.assertEqual(self.api("reader").post(path, {"image": image.pk}).status_code, 403)
        self.assertEqual(self.api().post(path, {"image": image.pk}).status_code, 403)
        refused = self.api("root").post(path, {"image": image.pk})
        self.assertEqual(refused.status_code, 409, refused.content)
        self.assertIn("archive", refused.json()["error"]["message"])
        self.assertEqual(self.api("root").post(path, {"image": "x"}).status_code, 400)
        self.assertEqual(self.api("root").post(path, {"image": 999999}).status_code, 404)
        removed = self.mcp("root").tool(
            "remove_host_image", host_id=self.host.pk, image_id=image.pk
        )
        self.assertFalse(removed["isError"], removed)
        self.assertEqual(removed["structuredContent"]["operation"]["kind"], "image_remove")
        self.assertEqual(self.api().delete(f"{path}/{image.pk}").status_code, 403)


class HostVolumeAndCheckTests(ApiFixture):
    """``/hosts/<id>/volumes``, ``/hosts/<id>/checks`` and their tools."""

    def test_orphan_volume(self) -> None:
        """Listed, removed once (202), a second removal refused while queued."""
        OrphanVolume.objects.create(host=self.host, name="old-data", seen_at=timezone.now())
        path = f"hosts/{self.host.pk}/volumes"
        self.assertEqual(self.api().get(path).status_code, 403)
        listed = self.mcp("root").tool("list_host_volumes", host_id=self.host.pk)
        self.assertEqual(listed["structuredContent"], self.api("root").get(path).json())
        self.assertEqual(listed["structuredContent"]["orphans"][0]["name"], "old-data")
        self.assertEqual(self.api("reader").delete(f"{path}/old-data").status_code, 403)
        response = self.api("root").delete(f"{path}/old-data")
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["operation"]["kind"], Operation.Kind.VOLUME_REMOVE)
        again = self.mcp("root").tool("remove_host_volume", host_id=self.host.pk, name="old-data")
        self.assertEqual(again["structuredContent"]["error"]["code"], "refused")
        self.assertEqual(self.api("root").delete(f"{path}/missing").status_code, 404)

    def test_checks(self) -> None:
        """Newest first, filtered by status, paged as the tool."""
        HostCheck.objects.create(host=self.host, ok=True, summary="fine")
        HostCheck.objects.create(host=self.host, ok=False, summary="docker down")
        path = f"hosts/{self.host.pk}/checks"
        self.assertEqual(self.api().get(path).status_code, 403)
        errors = self.api("root").get(path, status="error").json()
        self.assertEqual([row["summary"] for row in errors["results"]], ["docker down"])
        tool = self.mcp("root").tool("list_host_checks", host_id=self.host.pk, status="error")
        self.assertEqual(tool["structuredContent"], errors)
        self.assertEqual(self.api("root").get(path, status="bad").status_code, 400)
