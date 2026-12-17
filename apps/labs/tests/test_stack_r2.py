"""Review r2 fixes: wait-for healthy needs a healthcheck, the REST API saves stacks under the
version check, a lab rename that would break the container names, duplicate keeps the stages."""

from django.test import TestCase

from apps.api.models import ApiToken
from apps.api.services.access import Caller
from apps.api.services.actions import topology as api_topology
from apps.api.services.errors import Conflict
from apps.labs.forms import LabSettingsForm
from apps.labs.models import LabStack, Node
from apps.labs.services.duplicate import duplicate_lab
from apps.labs.services.topology import TopologyInvalid, lab_payload, save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates, node, payload


def codes(raised) -> list[str]:
    """The codes of the blocking issues of a refused save."""
    return [issue.code for issue in raised.exception.result.blocking]


class R2Tests(TestCase):
    """A lab ``lab1`` with instance ``tool1`` (tool waits for tool1-db healthy)."""

    def setUp(self) -> None:
        """Templates, owner, lab, instance."""
        make_templates()
        self.owner = make_user("ana")
        self.host = make_host()
        self.lab = make_lab(self.owner, self.host, name="lab1")
        self.stack = make_stack()
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        save_topology(self.lab, with_stack(nodes, instances), self.owner, None)
        self.caller = Caller(self.owner, ApiToken(scope=ApiToken.Scope.WRITE))

    def test_healthcheck_removed_from_a_waited_member(self) -> None:
        """Removing the db healthcheck while tool waits for it healthy is refused."""
        data = lab_payload(self.lab)
        db = next(n for n in data["nodes"] if n["name"] == "tool1-db")
        db["advanced"] = {}
        with self.assertRaises(TopologyInvalid) as raised:
            save_topology(self.lab, data, self.owner, data["expected_version"])
        self.assertIn("wait_for_no_healthcheck", codes(raised))
        # The same through the REST API.
        with self.assertRaises(Exception) as api:
            api_topology.save(self.caller, self.lab.pk, data)
        self.assertIn("healthcheck", str(api.exception))

    def test_any_node_waiting_for_an_app_without_healthcheck(self) -> None:
        """Any node waiting for a plain app: r2 waits for app1 healthy, app1 has none. A
        router target is left alone (its image carries a healthcheck)."""
        lab = make_lab(self.owner, self.host, name="lab2")
        wait = {"create": {"wait-for": [{"node": "app1", "stage": "healthy"}]}}
        router_wait = {"create": {"wait-for": [{"node": "r2", "stage": "healthy"}]}}
        data = payload(
            [
                node("new-1", "app1", template="linux"),
                node("new-2", "r2", stages=wait),
                node("new-3", "r3", stages=router_wait),
            ]
        )
        with self.assertRaises(TopologyInvalid) as raised:
            save_topology(lab, data, self.owner, None)
        self.assertIn("wait_for_no_healthcheck", codes(raised))
        data["nodes"][0]["advanced"] = {"healthcheck": {"test": ["CMD", "true"]}}
        save_topology(lab, data, self.owner, None)

    def test_api_stale_version_is_a_conflict(self) -> None:
        """A client of an older version that drops the instance gets 409 conflict."""
        old = lab_payload(self.lab)
        current = lab_payload(self.lab)
        save_topology(self.lab, current, self.owner, current["expected_version"])
        old["stacks"] = []
        old["nodes"] = [n for n in old["nodes"] if n["stack"] is None]
        with self.assertRaises(Conflict) as raised:
            api_topology.save(self.caller, self.lab.pk, old)
        self.assertEqual(raised.exception.code, "conflict")

    def test_api_save_at_the_current_version_deletes_an_instance(self) -> None:
        """The REST save removes an instance with its members, as the studio does."""
        data = lab_payload(self.lab)
        data["stacks"] = []
        data["nodes"] = [n for n in data["nodes"] if n["stack"] is None]
        api_topology.save(self.caller, self.lab.pk, data)
        self.assertFalse(LabStack.objects.filter(lab=self.lab).exists())
        self.assertFalse(Node.objects.filter(lab=self.lab).exists())

    def test_rename_breaking_container_names_refused(self) -> None:
        """The Settings form refuses a name that makes clab-<lab>-tool1-db pass 63."""
        long_name = "a" * 50  # clab-<50>-tool1-db: 64 characters
        form = LabSettingsForm(
            {"name": long_name, "description": "", "tags": ""}, instance=self.lab
        )
        self.assertFalse(form.is_valid())
        self.assertIn("tool1-db", form.errors["name"][0])
        form = LabSettingsForm({"name": "a" * 30, "description": "", "tags": ""}, instance=self.lab)
        self.assertTrue(form.is_valid(), form.errors)

    def test_duplicate_keeps_member_stages(self) -> None:
        """A user's own wait-for on a member survives the copy."""
        tool = Node.objects.get(lab=self.lab, name="tool1")
        tool.stages = {
            "create": {"wait-for": [{"node": "tool1-db", "stage": "healthy"}]},
            "configure": {"wait-for": [{"node": "tool1-db", "stage": "create"}]},
        }
        tool.save(update_fields=["stages"])
        copy = duplicate_lab(self.lab, name="lab1-copy", host=self.host, user=self.owner)
        self.assertEqual(copy.nodes.get(name="tool1").stages, tool.stages)
