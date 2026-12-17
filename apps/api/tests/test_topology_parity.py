"""The topology of a lab through REST and MCP, with the rules of the studio save: stack
instances, the granular edits and the full save."""

import json

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import LabStack
from apps.labs.tests.test_stacks import make_stack, stack_nodes


class StackInstanceSaveTests(ApiFixture):
    """``PUT /labs/<id>/topology`` adds and removes stack instances as the studio save does."""

    def setUp(self) -> None:
        """The two-router lab and the test stack (two members, one secret)."""
        super().setUp()
        self.stack = make_stack()

    def with_instance(self, name: str = "tool1") -> dict:
        """Return the stored topology with a new instance ``name`` dropped in it."""
        data = self.api().get(self.lab_path("/topology")).json()
        data["nodes"] += stack_nodes(self.stack, "new-1", name)
        data["stacks"] = [*data["stacks"], {"id": "new-1", "stack": self.stack.slug, "name": name}]
        return data

    def test_rest_adds_and_removes_an_instance(self) -> None:
        """A writer adds the instance with its members and secrets; no answer holds a secret;
        a save that leaves it out removes it with its members."""
        response = self.api("carol").put(self.lab_path("/topology"), self.with_instance())
        self.assertEqual(response.status_code, 200, response.content)
        instance = LabStack.objects.get(lab=self.lab)
        secret = instance.get_secrets()["db_password"]
        self.assertTrue(secret)
        self.assertEqual(instance.members.count(), 2)
        self.assertNotIn(secret, response.content.decode())
        read = self.api("bob").get(self.lab_path("/topology"))
        self.assertNotIn(secret, read.content.decode())
        mcp_read = self.mcp("bob").tool("get_topology", lab_id=self.lab.pk)
        self.assertNotIn(secret, json.dumps(mcp_read))
        stored = read.json()
        stored["stacks"] = []
        stored["nodes"] = [node for node in stored["nodes"] if node["stack"] is None]
        removed = self.api().put(self.lab_path("/topology"), stored)
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertFalse(LabStack.objects.filter(lab=self.lab).exists())
        self.assertEqual(self.lab.nodes.count(), 2)

    def test_reader_and_read_token_refused(self) -> None:
        """A read share and a read token cannot save; nothing is created."""
        self.assertEqual(
            self.api("bob").put(self.lab_path("/topology"), self.with_instance()).status_code,
            403,
        )
        self.assertEqual(
            self.api("reader").put(self.lab_path("/topology"), self.with_instance()).status_code,
            403,
        )
        self.assertFalse(LabStack.objects.exists())

    def test_member_rules_of_the_studio(self) -> None:
        """A member renamed alone is refused with the studio's code; nothing is written."""
        data = self.with_instance()
        member = next(node for node in data["nodes"] if node.get("stack") == "new-1")
        member["name"] = "renamed"
        response = self.api().put(self.lab_path("/topology"), data)
        self.assertEqual(response.status_code, 422, response.content)
        codes = [issue["code"] for issue in response.json()["error"]["details"]["errors"]]
        self.assertIn("member_renamed", codes)
        self.assertFalse(LabStack.objects.exists())


class GranularEditRestTests(ApiFixture):
    """The edits of the MCP tools as REST endpoints: one service, the same answers."""

    def test_build_and_take_apart(self) -> None:
        """Add a node, link it, change it, then remove the link and the node, through REST."""
        client = self.api("carol")
        added = client.post(self.lab_path("/nodes"), {"template": "srl", "name": "r9"})
        self.assertEqual(added.status_code, 201, added.content)
        self.assertEqual(added.json()["changed"], "node r9 (srl) added")
        linked = client.post(self.lab_path("/links"), {"a_node": "r9", "b_node": "spine1"})
        self.assertEqual(linked.status_code, 201, linked.content)
        self.assertIn("r9:e1-1 - spine1:e1-2", linked.json()["changed"])
        changed = client.patch(self.lab_path("/nodes/r9"), {"fields": {"memory_mb": 2048}})
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(self.lab.nodes.get(name="r9").memory_mb, 2048)
        unlinked = client.delete(self.lab_path("/links") + "?a_node=r9&b_node=spine1")
        self.assertEqual(unlinked.status_code, 200, unlinked.content)
        self.assertEqual(self.lab.links.count(), 1)
        removed = client.delete(self.lab_path("/nodes/r9"))
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertEqual(removed.json()["changed"], "node r9 removed with 0 link(s)")
        self.assertFalse(self.lab.nodes.filter(name="r9").exists())
        link = self.lab.links.get()
        by_id = client.delete(self.lab_path(f"/links/{link.pk}"))
        self.assertEqual(by_id.status_code, 200, by_id.content)
        self.assertEqual(self.lab.links.count(), 0)

    def test_same_answer_as_the_tool(self) -> None:
        """The REST add and the MCP add of the same node answer the same keys and text."""
        rest = self.api().post(self.lab_path("/nodes"), {"template": "srl"}).json()
        self.api().delete(self.lab_path("/nodes/r1"))
        tool = self.mcp().tool("add_node", lab_id=self.lab.pk, template="srl")
        self.assertEqual(rest["changed"], tool["structuredContent"]["changed"])
        self.assertEqual(set(rest), set(tool["structuredContent"]))

    def test_refusals(self) -> None:
        """A read share, a read token, a stale version, a bad version and an unknown node."""
        self.assertEqual(
            self.api("bob").post(self.lab_path("/nodes"), {"template": "srl"}).status_code, 403
        )
        self.assertEqual(self.api("reader").delete(self.lab_path("/nodes/spine1")).status_code, 403)
        self.assertEqual(self.api("sam").delete(self.lab_path("/nodes/spine1")).status_code, 404)
        version = self.lab.topology_version
        stale = self.api().delete(self.lab_path(f"/nodes/spine1?expected_version={version - 1}"))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "conflict")
        bad = self.api().delete(self.lab_path("/nodes/spine1?expected_version=x"))
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.api().delete(self.lab_path("/nodes/ghost")).status_code, 404)
        self.assertEqual(self.lab.nodes.count(), 2)

    def test_instances(self) -> None:
        """POST and DELETE on the instances add and remove one as the MCP tools; a reader is
        refused; the answer holds no secret."""
        stack = make_stack()
        refused = self.api("bob").post(self.lab_path("/instances"), {"stack": stack.slug})
        self.assertEqual(refused.status_code, 403)
        added = self.api().post(self.lab_path("/instances"), {"stack": stack.slug, "name": "t1"})
        self.assertEqual(added.status_code, 201, added.content)
        instance = LabStack.objects.get(lab=self.lab, name="t1")
        self.assertNotIn(instance.get_secrets()["db_password"], added.content.decode())
        self.assertEqual(self.api().delete(self.lab_path("/instances/ghost")).status_code, 404)
        removed = self.api().delete(self.lab_path("/instances/t1"))
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertFalse(LabStack.objects.filter(lab=self.lab).exists())


class SaveTopologyToolTests(ApiFixture):
    """``save_topology``: the REST ``PUT /labs/<id>/topology`` as an MCP tool."""

    def test_save(self) -> None:
        """A writer saves a changed payload; the answer has the keys of the REST save."""
        data = self.mcp().tool("get_topology", lab_id=self.lab.pk)["structuredContent"]
        data["links"] = []
        result = self.mcp("carol").tool("save_topology", lab_id=self.lab.pk, topology=data)
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.lab.links.count(), 0)
        rest = self.api().put(
            self.lab_path("/topology"), self.api().get(self.lab_path("/topology")).json()
        )
        self.assertEqual(set(result["structuredContent"]), set(rest.json()))

    def test_refusals(self) -> None:
        """A read share, a read token, a stale version and a blocking error save nothing."""
        data = self.mcp().tool("get_topology", lab_id=self.lab.pk)["structuredContent"]
        data["links"] = []
        bob = self.mcp("bob").tool("save_topology", lab_id=self.lab.pk, topology=data)
        self.assertEqual(bob["structuredContent"]["error"]["code"], "lab_read_only")
        reader = self.mcp("reader").tool("save_topology", lab_id=self.lab.pk, topology=data)
        self.assertEqual(reader["structuredContent"]["error"]["code"], "read_only_token")
        stale = dict(data, expected_version=data["expected_version"] - 1)
        conflict = self.mcp().tool("save_topology", lab_id=self.lab.pk, topology=stale)
        self.assertEqual(conflict["structuredContent"]["error"]["code"], "conflict")
        invalid = dict(data, nodes=[dict(data["nodes"][0], template="no-such")])
        refused = self.mcp().tool("save_topology", lab_id=self.lab.pk, topology=invalid)
        self.assertTrue(refused["isError"], refused)
        self.assertEqual(self.lab.links.count(), 1)


class ReservedLabelTests(ApiFixture):
    """A node label NetStudio sets itself is refused through REST and MCP as in the studio."""

    def test_rest_and_mcp(self) -> None:
        """REST and the MCP tool report the reserved label as the studio validation does."""
        fields = {"advanced": {"labels": {"netstudio.lab": "1"}}}
        rest = self.api().patch(self.lab_path("/nodes/spine1"), {"fields": fields})
        self.assertIn("netstudio.lab cannot be set", rest.content.decode(), rest.content)
        tool = self.mcp().tool("set_node", lab_id=self.lab.pk, node="spine1", fields=fields)
        self.assertIn("netstudio.lab cannot be set", json.dumps(tool))
