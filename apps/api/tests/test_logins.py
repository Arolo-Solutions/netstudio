"""The login of a node and of a stack instance through REST and MCP, as the login dialogs of
the Nodes tab (``LoginCrud``): any lab state, write access, the password never returned."""

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import Lab, LabStack
from apps.labs.tests.test_stacks import make_stack, stack_nodes

SECRET = "N3w-pass-w0rd"


class NodeLoginTests(ApiFixture):
    """``PUT /labs/<id>/nodes/<node>/login`` and ``set_node_login``."""

    def setUp(self) -> None:
        """The lab runs: set_node cannot change a login there, the login dialog can."""
        super().setUp()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.path = self.lab_path("/nodes/spine1/login")

    def test_rest_on_a_running_lab(self) -> None:
        """A writer saves the login; the answer and the activity hold no password."""
        response = self.api("carol").put(self.path, {"username": "ops", "password": SECRET})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["username"], "ops")
        self.assertTrue(response.json()["changed"])
        self.assertNotIn(SECRET, response.content.decode())
        node = self.lab.nodes.get(name="spine1")
        self.assertEqual((node.credentials_username, node.credentials_password), ("ops", SECRET))
        operations = self.api().get(self.lab_path("/operations")).content.decode()
        self.assertIn("Login of spine1 changed: ops.", operations)
        self.assertNotIn(SECRET, operations)

    def test_mcp_and_set_node(self) -> None:
        """The tool saves the login where set_node is refused (deployed lab)."""
        topology = self.mcp().tool(
            "set_node", lab_id=self.lab.pk, node="spine1", fields={"credentials": {"username": "x"}}
        )
        self.assertEqual(topology["structuredContent"]["error"]["code"], "read_only")
        result = self.mcp().tool(
            "set_node_login", lab_id=self.lab.pk, node="spine1", username="ops", password=SECRET
        )
        self.assertFalse(result["isError"], result)
        self.assertNotIn(SECRET, str(result))
        again = self.mcp().tool(
            "set_node_login", lab_id=self.lab.pk, node="spine1", username="ops", password=SECRET
        )
        self.assertFalse(again["structuredContent"]["changed"])

    def test_refusals_and_errors(self) -> None:
        """A read share, a read token; an unknown node; a password without username."""
        body = {"username": "ops", "password": SECRET}
        self.assertEqual(self.api("bob").put(self.path, body).status_code, 403)
        self.assertEqual(self.api("reader").put(self.path, body).status_code, 403)
        self.assertEqual(self.api().put(self.lab_path("/nodes/ghost/login"), body).status_code, 404)
        bad = self.api().put(self.path, {"username": "", "password": SECRET})
        self.assertEqual(bad.status_code, 422, bad.content)
        self.assertIn("username", bad.json()["error"]["details"]["fields"])
        self.assertEqual(self.lab.nodes.get(name="spine1").credentials_username, "")


class InstanceLoginTests(ApiFixture):
    """``PUT /labs/<id>/instances/<instance>/login`` and ``set_instance_login``."""

    def setUp(self) -> None:
        """A stack instance tool1 in the lab."""
        super().setUp()
        stack = make_stack()
        data = self.api().get(self.lab_path("/topology")).json()
        data["nodes"] += stack_nodes(stack, "new-1", "tool1")
        data["stacks"] = [{"id": "new-1", "stack": stack.slug, "name": "tool1"}]
        self.assertEqual(self.api().put(self.lab_path("/topology"), data).status_code, 200)
        self.path = self.lab_path("/instances/tool1/login")

    def test_rest_and_mcp(self) -> None:
        """REST saves the login, MCP puts it back to the stack's; no password returned."""
        response = self.api("carol").put(self.path, {"username": "admin", "password": SECRET})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(SECRET, response.content.decode())
        instance = LabStack.objects.get(lab=self.lab)
        self.assertEqual((instance.login_username, instance.login_password), ("admin", SECRET))
        back = self.mcp().tool(
            "set_instance_login", lab_id=self.lab.pk, instance="tool1", username=""
        )
        self.assertFalse(back["isError"], back)
        self.assertEqual(LabStack.objects.get(lab=self.lab).login_username, "")

    def test_refusals(self) -> None:
        """A read share and an unknown instance."""
        body = {"username": "admin", "password": SECRET}
        self.assertEqual(self.api("bob").put(self.path, body).status_code, 403)
        missing = self.api().put(self.lab_path("/instances/ghost/login"), body)
        self.assertEqual(missing.status_code, 404)
