"""One share at a time through REST and MCP, as the Shares panel does (``ShareCrud``): add a
share, change its access, remove it, open the lab to everyone. The replace-all stays."""

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import Lab, LabShare


class GranularShareTests(ApiFixture):
    """alice owns the lab (admin access), carol writes it, bob reads it."""

    def share_of(self, user) -> LabShare:
        """Return the share of ``user`` on the lab."""
        return self.lab.shares.get(user=user)

    def test_rest_add_change_remove(self) -> None:
        """The owner adds sam, changes bob to write, removes bob."""
        added = self.api().post(
            self.lab_path("/shares"), {"target": f"user:{self.sam.pk}", "access": "read"}
        )
        self.assertEqual(added.status_code, 201, added.content)
        self.assertEqual(added.json()["share"]["access"], "read")
        self.assertEqual(self.api("sam").get(self.lab_path()).status_code, 200)
        bob = self.share_of(self.bob)
        changed = self.api().patch(self.lab_path(f"/shares/{bob.pk}"), {"access": "write"})
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(self.share_of(self.bob).access, "write")
        removed = self.api().delete(self.lab_path(f"/shares/{bob.pk}"))
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertEqual(removed.json()["removed"], "bob")
        self.assertFalse(self.lab.shares.filter(user=self.bob).exists())

    def test_rest_everyone(self) -> None:
        """Everyone at read, then the listed users and teams only."""
        path = self.lab_path("/shares/everyone")
        opened = self.api().put(path, {"everyone_access": "read"})
        self.assertEqual(opened.status_code, 200, opened.content)
        self.assertEqual(opened.json()["everyone_access"], "read")
        closed = self.api().put(path, {"everyone_access": None})
        self.assertEqual(closed.status_code, 200, closed.content)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).everyone_access, "")

    def test_refusals(self) -> None:
        """A writer is not an admin; a read token, a stranger; nothing changes."""
        body = {"target": f"user:{self.sam.pk}", "access": "read"}
        carol = self.api("carol").post(self.lab_path("/shares"), body)
        self.assertEqual(carol.status_code, 403)
        self.assertEqual(carol.json()["error"]["code"], "lab_admin_only")
        self.assertEqual(self.api("reader").post(self.lab_path("/shares"), body).status_code, 403)
        bob = self.share_of(self.bob)
        self.assertEqual(
            self.api("sam").delete(self.lab_path(f"/shares/{bob.pk}")).status_code, 404
        )
        tool = self.mcp("carol").tool("remove_share", lab_id=self.lab.pk, share_id=bob.pk)
        self.assertEqual(tool["structuredContent"]["error"]["code"], "lab_admin_only")
        self.assertEqual(self.lab.shares.count(), 3)

    def test_errors(self) -> None:
        """An unknown user is a 422 on its field, an unknown share a 404, a bad access 422."""
        unknown = self.api().post(
            self.lab_path("/shares"), {"target": "user:999999", "access": "read"}
        )
        self.assertEqual(unknown.status_code, 422, unknown.content)
        self.assertEqual(self.api().delete(self.lab_path("/shares/999999")).status_code, 404)
        bob = self.share_of(self.bob)
        bad = self.api().patch(self.lab_path(f"/shares/{bob.pk}"), {"access": "owner"})
        self.assertEqual(bad.status_code, 422, bad.content)

    def test_mcp_tools(self) -> None:
        """add_share, set_share_access, set_everyone_access, remove_share on the same service."""
        client = self.mcp()
        added = client.tool(
            "add_share", lab_id=self.lab.pk, target=f"user:{self.sam.pk}", access="write"
        )
        self.assertFalse(added["isError"], added)
        share_id = added["structuredContent"]["share"]["id"]
        changed = client.tool(
            "set_share_access", lab_id=self.lab.pk, share_id=share_id, access="admin"
        )
        self.assertFalse(changed["isError"], changed)
        self.assertEqual(LabShare.objects.get(pk=share_id).access, "admin")
        everyone = client.tool("set_everyone_access", lab_id=self.lab.pk, everyone_access="write")
        self.assertEqual(everyone["structuredContent"]["everyone_access"], "write")
        removed = client.tool("remove_share", lab_id=self.lab.pk, share_id=share_id)
        self.assertFalse(removed["isError"], removed)
        self.assertFalse(LabShare.objects.filter(pk=share_id).exists())
        read_token = self.mcp("reader").tool("remove_share", lab_id=self.lab.pk, share_id=1)
        self.assertEqual(read_token["structuredContent"]["error"]["code"], "read_only_token")
