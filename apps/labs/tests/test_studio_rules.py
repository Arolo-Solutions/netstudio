"""Rules of the studio that the server alone checks.

The studio used to refuse these edits in JavaScript as well (``static/js/studio/model.js``).
A rule lives in one place, the server: the studio applies the edit, sends the payload to
``POST validate`` and shows the issue on the field it concerns. These tests are the Python
side of the JavaScript tests removed with those copies.
"""

from django.test import TestCase

from apps.labs.models import Node
from apps.labs.models.node_file import MAX_NODE_FILE_BYTES
from apps.labs.services.node_options import MAX_LICENSE_BYTES
from apps.labs.services.studio import studio_config
from apps.labs.services.topology import lab_payload, parse_payload, save_topology, validate
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import link, load_images, make_templates, node, payload


class StudioRulesTests(TestCase):
    """Rules once copied in the studio script, checked on the payload the studio sends."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates, a draft lab on a host with every library image, the test stack."""
        make_templates()
        cls.user = make_user("ana")
        host = make_host()
        load_images(host)
        cls.lab = make_lab(cls.user, host, name="lab1")
        cls.stack = make_stack()

    def issues(self, data: dict) -> list:
        """The errors of ``data`` for the lab."""
        return validate(self.lab, parse_payload(data)).errors

    def assertIssue(self, data: dict, where: str, field, code: str, blocking: bool):
        """``data`` has the error ``code`` on ``where`` and ``field``, blocking or not."""
        wanted = (where, field, code)
        found = [i for i in self.issues(data) if (i.target, i.field, i.code) == wanted]
        self.assertTrue(found, f"{code} on {where} {field} not in {self.issues(data)}")
        self.assertEqual(found[0].blocking, blocking)
        return found[0]

    def instance(self, name: str = "tool1", instance_id: str = "new-1", start: int = 10):
        """The payload nodes and instance of a drop of the stack named ``name``."""
        nodes = stack_nodes(self.stack, instance_id, name, start)
        return nodes, {"id": instance_id, "stack": self.stack.slug, "name": name}

    # Instance names (model.js renameInstance).

    def test_invalid_instance_name(self) -> None:
        """Upper case or a space: refused on the instance name field."""
        nodes, spec = self.instance("Bad Name")
        issue = self.assertIssue(
            with_stack(nodes, [spec]), "stack:new-1", "name", "invalid_name", True
        )
        self.assertIn("lower case", issue.message)

    def test_instance_name_taken(self) -> None:
        """Two instances with one name: refused on the instance name field."""
        first, spec1 = self.instance("tool1", "new-1", 10)
        second, spec2 = self.instance("tool2", "new-2", 50)
        spec2["name"] = "tool1"
        data = with_stack(first + second, [spec1, spec2])
        self.assertIssue(data, "stack:new-2", "name", "duplicate_name", True)

    def test_member_name_taken_by_a_node(self) -> None:
        """An instance renamed so that a member takes the name of a plain node: both nodes are
        reported on their name, the save is refused."""
        nodes, spec = self.instance("tool1")
        data = with_stack([*nodes, node("new-5", "tool1-db")], [spec])
        member = next(n for n in nodes if n["name"] == "tool1-db")
        self.assertIssue(data, f"node:{member['id']}", "name", "duplicate_name", True)
        self.assertIssue(data, "node:new-5", "name", "duplicate_name", True)

    def test_renamed_member_reported_on_its_name(self) -> None:
        """A member renamed alone (the studio greys the field, the API does not)."""
        nodes, spec = self.instance("tool1")
        nodes[1]["name"] = "db"
        issue = self.assertIssue(
            with_stack(nodes, [spec]), f"node:{nodes[1]['id']}", "name", "member_renamed", True
        )
        self.assertIn("tool1-db", issue.message)

    # Links (model.js linkRefusal).

    def test_self_link_and_member_link(self) -> None:
        """A link from a node to itself, a link to a stack member: on the link."""
        nodes, spec = self.instance("tool1")
        router = node("new-5", "r1")
        member = nodes[0]["id"]
        data = with_stack(
            [*nodes, router],
            [spec],
            [
                link("new-6", "new-5", "e1-1", "new-5", "e1-2"),
                link("new-7", "new-5", "e1-3", member, "eth1"),
            ],
        )
        self.assertIssue(data, "link:new-6", None, "self_link", True)
        self.assertIssue(data, "link:new-7", None, "stack_member_link", True)

    # Resources (model.js positive).

    def test_cpu_and_memory_at_zero_or_below(self) -> None:
        """0 or a negative CPU or memory: refused on the field."""
        for cpu, memory in ((0, 0), (-3, -1024)):
            with self.subTest(cpu=cpu, memory=memory):
                data = payload([node("new-1", "r1", cpu=cpu, memory_mb=memory)])
                self.assertIssue(data, "node:new-1", "cpu", "invalid_cpu", True)
                self.assertIssue(data, "node:new-1", "memory_mb", "invalid_memory", True)

    # The automatic address of an app off the management network (model.js setNodeField).

    def test_app_off_mgmt_drops_its_automatic_address(self) -> None:
        """The studio sends the old automatic address with ``mgmt_on`` off: no issue, and the
        save stores none."""
        result = save_topology(self.lab, payload([node("new-1", "app1", "linux")]), self.user, None)
        Node.objects.filter(pk=result.ids["new-1"]).update(mgmt_ipv4="172.20.3.11")
        data = lab_payload(self.lab)
        data["nodes"][0]["mgmt_on"] = False
        self.assertEqual(self.issues(data), [])
        save_topology(self.lab, data, self.user, data["expected_version"])
        self.assertIsNone(lab_payload(self.lab)["nodes"][0]["mgmt_ipv4"])

    # Rows added in the studio, reported on their row ("add then flag").

    def test_forward_issues_on_the_row_of_the_rule(self) -> None:
        """A node port out of 1-65535 (blocking), a port forwarded twice (on the second rule,
        blocking), a name over 100 characters: each on ``forwards.<rule id>``."""
        forwards = [
            {"id": "new-2", "node_port": 22, "protocol": "tcp", "host_port": None},
            {"id": "new-3", "node_port": 22, "protocol": "tcp", "host_port": None},
            {"id": "new-4", "node_port": 70000, "protocol": "tcp", "host_port": None},
            {"id": "new-5", "node_port": 80, "protocol": "tcp", "description": "x" * 101},
        ]
        data = payload([node("new-1", "r1", forwards=forwards)])
        self.assertIssue(data, "node:new-1", "forwards.new-3", "forward_used_twice", True)
        self.assertIssue(data, "node:new-1", "forwards.new-4", "invalid_forward_port", True)
        self.assertIssue(data, "node:new-1", "forwards.new-5", "too_long", True)
        rows = {i.field for i in self.issues(data)}
        self.assertNotIn("forwards.new-2", rows, "the first rule of a port is not the one added")

    def test_volume_issues_on_the_row_of_the_volume(self) -> None:
        """A volume without a name, or on a relative path: on ``volumes.<volume id>``."""
        volumes = [
            {"id": "new-2", "name": "", "path": "/data"},
            {"id": "new-3", "name": "logs", "path": "var/log"},
        ]
        data = payload([node("new-1", "app1", "linux", volumes=volumes)])
        self.assertIssue(data, "node:new-1", "volumes.new-2", "invalid_volume_name", False)
        issue = self.assertIssue(data, "node:new-1", "volumes.new-3", "invalid_volume_path", False)
        self.assertIn("absolute", issue.message)

    def test_license_empty_or_too_large(self) -> None:
        """An empty license file, or one over the limit: on the field ``license``."""
        data = payload([node("new-1", "r1", license={"filename": "srl.key", "content": " \n"})])
        self.assertIssue(data, "node:new-1", "license", "empty", True)
        data["nodes"][0]["license"]["content"] = "k" * (MAX_LICENSE_BYTES + 1)
        self.assertIssue(data, "node:new-1", "license", "too_large", True)

    def test_file_issues_on_the_row_of_the_file(self) -> None:
        """A file without a name, on a relative path, or over the limit: on ``files.<id>``."""
        files = [
            {"id": "new-2", "name": "", "path": "/a.txt", "content": "a"},
            {"id": "new-3", "name": "b.txt", "path": "b.txt", "content": "b"},
            {
                "id": "new-4",
                "name": "c.txt",
                "path": "/c.txt",
                "content": "c" * (MAX_NODE_FILE_BYTES + 1),
            },
        ]
        data = payload([node("new-1", "r1", files=files)])
        self.assertIssue(data, "node:new-1", "files.new-2", "invalid_file_name", True)
        self.assertIssue(data, "node:new-1", "files.new-3", "invalid_file_path", True)
        self.assertIssue(data, "node:new-1", "files.new-4", "too_large", True)

    def test_studio_config_gives_the_file_limits(self) -> None:
        """The browser reads no file over the server limits: they come from the config."""
        config = studio_config(self.lab, can_write=True, user=self.user)
        self.assertEqual(config["max_file_bytes"], MAX_NODE_FILE_BYTES)
        self.assertEqual(config["max_license_bytes"], MAX_LICENSE_BYTES)

    # Packs: they are chosen for the lab; a new instance brings none.

    def test_a_new_instance_brings_no_pack_and_its_packs_key_is_ignored(self) -> None:
        """``packs`` sent for an instance (by an older studio) is ignored; a stack link
        left from before ``no default pack`` adds nothing either."""
        from apps.catalog.services.packs import set_stack_packs
        from apps.catalog.tests.test_packs import make_pack
        from apps.labs.services.lab_packs import lab_packs

        first, other = make_pack("First"), make_pack("Other")
        set_stack_packs(self.stack, [first.pk])
        nodes, spec = self.instance("tool1")
        spec["packs"] = [other.pk]
        save_topology(self.lab, with_stack(nodes, [spec]), self.user, None)
        self.assertEqual(lab_packs(self.lab), [])
        self.assertNotIn("packs", lab_payload(self.lab)["stacks"][0])
