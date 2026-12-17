"""``InstanceCrud`` and ``ReadCrud``, and the endpoints and tools that expose them."""

from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound
from apps.labs.models import LabShare
from apps.labs.services.instance_crud import InstanceCrud
from apps.labs.services.read_crud import ReadCrud
from apps.labs.tests.helpers import make_user
from apps.operations.models import Operation
from apps.operations.tests.test_provision import ProvisionTestCase


class InstanceFixture(ProvisionTestCase):
    """The running lab with its tool instance ``tool1``, a reader and a stranger."""

    def setUp(self) -> None:
        """Add a read share and a user with no access."""
        super().setUp()
        self.reader = make_user("reader")
        self.stranger = make_user("stranger")
        LabShare.objects.create(lab=self.lab, user=self.reader, access=LabShare.Access.READ)


class InstanceCrudTests(InstanceFixture):
    """Reading, provisioning and the choices of an instance."""

    def test_read_and_write_access(self) -> None:
        """A read share reads the instances and cannot change them; a stranger gets a 404."""
        _, rows = InstanceCrud(self.reader).list(self.lab.pk)
        self.assertEqual([item.name for item, _ in rows], ["tool1"])
        with self.assertRaises(Forbidden):
            InstanceCrud(self.reader).provision(self.lab.pk, "tool1")
        with self.assertRaises(NotFound):
            InstanceCrud(self.stranger).list(self.lab.pk)
        with self.assertRaises(NotFound):
            InstanceCrud(self.owner).get(self.lab.pk, "ghost")

    def test_instance_by_name_or_id(self) -> None:
        """An instance is found by its name or by its id."""
        by_name, _ = InstanceCrud(self.owner).get(self.lab.pk, "tool1")
        by_id, _ = InstanceCrud(self.owner).get(self.lab.pk, self.instance.pk)
        self.assertEqual(by_name.pk, by_id.pk)

    def test_provision_queues_an_operation(self) -> None:
        """Provisioning a running lab queues a ``tool_provision``; a second one is refused while
        it runs."""
        operation = InstanceCrud(self.owner).provision(self.lab.pk, "tool1")
        self.assertEqual(operation.kind, Operation.Kind.TOOL_PROVISION)
        with self.assertRaises(Conflict) as refused:
            InstanceCrud(self.owner).provision(self.lab.pk, "tool1")
        self.assertEqual(refused.exception.code, "refused")

    def test_arguments_are_checked(self) -> None:
        """Settings need the right shape."""
        crud = InstanceCrud(self.owner)
        with self.assertRaises(BadRequest):
            crud.set_settings(self.lab.pk, "tool1", {"values": ["x"]})

    def test_packs_of_the_lab(self) -> None:
        """An unknown pack id is refused, a list is needed; taking off the pack whose file the
        steps of the stack send is refused with the instance and the step."""
        crud = InstanceCrud(self.owner)
        with self.assertRaises(Conflict):
            crud.set_packs(self.lab.pk, [999999])
        with self.assertRaises(BadRequest):
            crud.set_packs(self.lab.pk, None)
        with self.assertRaisesMessage(Conflict, "tool1, steps of the stack"):
            crud.set_packs(self.lab.pk, [])
        (row,) = crud.lab_packs(self.lab.pk)[1]
        self.assertEqual(row["pack"].name, "Kit")
        with self.assertRaises(NotFound):
            crud.add_pack(self.lab.pk, 999999)


class ReadCrudTests(InstanceFixture):
    """The log of a container and the files of a volume."""

    def test_write_access_is_needed(self) -> None:
        """A log may hold what a reader must not see."""
        with self.assertRaises(Forbidden):
            ReadCrud(self.reader).logs(self.lab.pk, "pe1")
        with self.assertRaises(NotFound):
            ReadCrud(self.stranger).logs(self.lab.pk, "pe1")

    def test_logs_request_and_result(self) -> None:
        """A request is a pending operation of its own user; another user cannot read it."""
        operation = ReadCrud(self.owner).logs(self.lab.pk, "pe1", 200)
        outcome = ReadCrud(self.owner).result(self.lab.pk, operation.pk, "logs")
        self.assertEqual(outcome.state, "pending")
        other = make_user("other")
        LabShare.objects.create(lab=self.lab, user=other, access=LabShare.Access.WRITE)
        with self.assertRaises(NotFound):
            ReadCrud(other).result(self.lab.pk, operation.pk, "logs")
        with self.assertRaises(NotFound):
            ReadCrud(self.owner).result(self.lab.pk, operation.pk, "volume")

    def test_refusals(self) -> None:
        """A number of lines outside the choices, and a path outside a volume, are refused."""
        with self.assertRaises(Conflict) as refused:
            ReadCrud(self.owner).logs(self.lab.pk, "pe1", 7)
        self.assertEqual(refused.exception.code, "refused")
        with self.assertRaises(Conflict):
            ReadCrud(self.owner).volume(self.lab.pk, 999999, "/")
        with self.assertRaises(NotFound):
            ReadCrud(self.owner).take_file(self.lab.pk, 999999)


class InstanceSurfaceTests(InstanceFixture):
    """The REST endpoints and the MCP tools of the instances and the reads."""

    def setUp(self) -> None:
        """Tokens of the owner (write) and of the reader."""
        super().setUp()
        self.write = ApiClient(make_token(self.owner, name="owner-agent"))
        self.read = ApiClient(make_token(self.reader, name="reader-agent"))
        self.mcp = McpClient(make_token(self.owner, name="owner-mcp"))

    def path(self, suffix: str = "") -> str:
        """Return ``labs/<id>`` with ``suffix``."""
        return f"labs/{self.lab.pk}{suffix}"

    def test_list_and_get(self) -> None:
        """The reader reads the instances, with no secret in them."""
        rows = self.read.get(self.path("/instances")).json()["results"]
        self.assertEqual([row["name"] for row in rows], ["tool1"])
        self.assertTrue(rows[0]["provisioning"])
        one = self.read.get(self.path("/instances/tool1")).json()
        self.assertNotIn("account_password", str(one))
        self.assertEqual(self.read.get(self.path("/instances/ghost")).status_code, 404)

    def test_writes_are_guarded(self) -> None:
        """A read token is refused (403); so is a read share with a write token."""
        for method, suffix, body in (
            ("post", "/instances/tool1/provision", {}),
            ("post", "/instances/tool1/reset", {}),
            ("post", "/instances/tool1/forget", {}),
            ("put", "/instances/tool1/settings", {"values": {}}),
            ("put", "/packs", {"packs": []}),
            ("post", "/nodes/pe1/logs", {}),
        ):
            with self.subTest(path=suffix):
                response = getattr(self.read, method)(self.path(suffix), body)
                self.assertEqual(response.status_code, 403, response.content)

    def test_provision_and_settings(self) -> None:
        """Provision answers 202 with the operation; packs are kept; the routers are no longer
        chosen: the route is gone."""
        response = self.write.put(self.path("/instances/tool1/routers"), {"routers": []})
        self.assertEqual(response.status_code, 404, response.content)
        kit = self.read.get(self.path("/packs")).json()["results"][0]
        self.assertEqual(
            (kit["name"], kit["reaches"]), ("Kit", [{"instance": "tool1", "steps": 1}])
        )
        packs = self.write.put(self.path("/packs"), {"packs": [kit["id"]]})
        self.assertEqual(packs.status_code, 200, packs.content)
        self.assertEqual(self.write.put(self.path("/packs"), {"packs": []}).status_code, 409)
        self.assertEqual(self.write.put(self.path("/packs"), {}).status_code, 400)
        self.assertEqual(self.read.get(self.path("/packs")).status_code, 200)
        started = self.write.post(self.path("/instances/tool1/provision"), {})
        self.assertEqual(started.status_code, 202, started.content)
        again = self.write.post(self.path("/instances/tool1/provision"), {})
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "refused"))

    def test_forget_kept_values(self) -> None:
        """REST and MCP forget the values the steps kept, without a reset."""
        from apps.labs.models import LabStack

        instance = LabStack.objects.get(lab=self.lab, name="tool1")
        instance.set_provision_state(instance.get_provision_state() | {"token": "t", "id": "4"})
        instance.save(update_fields=["provision_state_encrypted"])
        response = self.write.post(self.path("/instances/tool1/forget"), {})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["forgotten"], ["id", "token"])
        instance.refresh_from_db()
        instance.set_provision_state(instance.get_provision_state() | {"token": "t"})
        instance.save(update_fields=["provision_state_encrypted"])
        forgot = self.mcp.tool(
            "instance_action", lab_id=self.lab.pk, instance="tool1", action="forget"
        )
        self.assertEqual(forgot["structuredContent"]["forgotten"], ["token"])

    def test_mcp_removes_and_adds_an_instance(self) -> None:
        """remove_instance and add_instance work on a stopped lab, as the studio does; a running
        lab refuses them."""
        from apps.labs.models import Lab, LabStack, Node

        instance = LabStack.objects.get(lab=self.lab, name="tool1")
        slug, members = instance.stack.slug, len(instance.stack.members)
        running = self.mcp.tool("remove_instance", lab_id=self.lab.pk, instance="tool1")
        self.assertTrue(running["isError"], running)
        self.assertTrue(LabStack.objects.filter(lab=self.lab, name="tool1").exists())
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        ghost = self.mcp.tool("remove_instance", lab_id=self.lab.pk, instance="ghost")
        self.assertTrue(ghost["isError"], ghost)
        done = self.mcp.tool("remove_instance", lab_id=self.lab.pk, instance="tool1")
        self.assertFalse(done.get("isError"), done)
        self.assertIn("stack instance tool1 removed", done["structuredContent"]["changed"])
        self.assertFalse(LabStack.objects.filter(lab=self.lab).exists())
        self.assertFalse(Node.objects.filter(lab=self.lab, stack__isnull=False).exists())
        self.assertTrue(Node.objects.filter(lab=self.lab, name="pe1").exists())
        added = self.mcp.tool("add_instance", lab_id=self.lab.pk, stack=slug, name="tool2")
        self.assertFalse(added.get("isError"), added)
        again = LabStack.objects.get(lab=self.lab)
        self.assertEqual(again.name, "tool2")
        self.assertEqual(again.members.count(), members)
        self.assertTrue(again.members.filter(name="tool2").exists(), "the web member")
        self.assertTrue(any(m.get("wait_for") for m in again.stack.members), "fixture waits")
        self.assertTrue([m for m in again.members.all() if m.stages], "the save sets stages")
        named = self.mcp.tool("add_instance", lab_id=self.lab.pk, stack=slug)
        self.assertFalse(named.get("isError"), named)
        self.assertTrue(
            LabStack.objects.filter(lab=self.lab, name=f"{again.stack.instance_name}1").exists(),
            "a default name is numbered, as in the studio",
        )
        unknown = self.mcp.tool("add_instance", lab_id=self.lab.pk, stack="nope")
        self.assertTrue(unknown["isError"], unknown)

    def test_logs_through_the_api(self) -> None:
        """The request answers 202; its result is pending until the daemon answers."""
        asked = self.write.post(self.path("/nodes/pe1/logs"), {"lines": 200})
        self.assertEqual(asked.status_code, 202, asked.content)
        operation = asked.json()["operation"]
        state = self.write.get(self.path(f"/reads/{operation}"), kind="logs").json()
        self.assertEqual(state["state"], "pending")
        wrong = self.write.get(self.path(f"/reads/{operation}"), kind="volume")
        self.assertEqual(wrong.status_code, 404)
        bad = self.write.post(self.path("/nodes/pe1/logs"), {"lines": "many"})
        self.assertEqual(bad.status_code, 400)

    def test_mcp_tools(self) -> None:
        """list_instances, instance_action and node_logs, and the refusal of a reader."""
        listed = self.mcp.tool("list_instances", lab_id=self.lab.pk)
        self.assertEqual(listed["structuredContent"]["results"][0]["name"], "tool1")
        routers = self.mcp.tool(
            "instance_action",
            lab_id=self.lab.pk,
            instance="tool1",
            action="set_routers",
            routers=[],
        )
        self.assertTrue(routers.get("isError"), routers)
        logs = self.mcp.tool("node_logs", lab_id=self.lab.pk, node="pe1", wait=0)
        self.assertEqual(logs["structuredContent"]["state"], "pending")
        reader = McpClient(make_token(self.reader, name="reader-mcp"))
        refused = reader.tool(
            "instance_action", lab_id=self.lab.pk, instance="tool1", action="reset"
        )
        self.assertTrue(refused["isError"])

    def test_mcp_lab_packs(self) -> None:
        """lab_packs lists for a reader, changes with write access, refuses an unknown action."""
        reader = McpClient(make_token(self.reader, name="reader-mcp"))
        listed = reader.tool("lab_packs", lab_id=self.lab.pk)
        (kit,) = listed["structuredContent"]["results"]
        self.assertEqual((kit["name"], kit["reaches"][0]["instance"]), ("Kit", "tool1"))
        self.assertTrue(
            reader.tool("lab_packs", lab_id=self.lab.pk, action="set", packs=[])["isError"]
        )
        kept = self.mcp.tool("lab_packs", lab_id=self.lab.pk, action="set", packs=[kit["id"]])
        self.assertFalse(kept.get("isError"), kept)
        moved = self.mcp.tool("lab_packs", lab_id=self.lab.pk, action="down", pack_id=kit["id"])
        self.assertFalse(moved.get("isError"), moved)
        self.assertTrue(self.mcp.tool("lab_packs", lab_id=self.lab.pk, action="nope")["isError"])
