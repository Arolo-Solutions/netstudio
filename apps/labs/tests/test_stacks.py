"""Stack instances in a lab: save, refusals, secrets, rendering.

Service tests of ``save_topology`` with ``stacks`` (the payload the studio sends after a drop),
the rules of a stack drop, the secrets (generated once, encrypted, never in the payload, the
preview, the Export or a stored job), and the placeholders resolved for a start only.
"""

import base64
import json
import zipfile
from io import BytesIO

from django.test import SimpleTestCase, TestCase

from apps.catalog.models import Stack
from apps.catalog.services import stacks as catalog_stacks
from apps.labs.models import LabStack, Node
from apps.labs.models.lab_stack import SECRET_LENGTH
from apps.labs.services.clab import preview_clab_yaml, render_clab_yaml
from apps.labs.services.configs import export_zip
from apps.labs.services.stack_render import StackContext, container_name, resolve
from apps.labs.services.studio import stack_data
from apps.labs.services.topology import (
    TopologyInvalid,
    lab_payload,
    parse_payload,
    save_topology,
)
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import LINUX_IMAGE, link, make_templates, node, payload
from apps.operations.services.deploy_files import SEALED_YAML, daemon_payload
from apps.operations.services.labs import _deploy_payload

DEFINITION = f"""web: tool
login: {{username: admin, password: pw}}
secrets: [db_password]
members:
  tool:
    template: linux
    image: {LINUX_IMAGE}
    env:
      DB_HOST: "${{node:db}}"
      DB_PASSWORD: "${{secret:db_password}}"
      WHERE: "${{instance}}@${{lab}}"
    files: {{/etc/tool.conf: "password=${{secret:db_password}}"}}
    forwards: ["8443/tcp HTTPS"]
    volumes: {{data: /app/storage}}
    wait_for: [db]
  db:
    template: linux
    image: {LINUX_IMAGE}
    env: {{POSTGRES_PASSWORD: "${{secret:db_password}}"}}
    advanced:
      healthcheck: {{test: ["CMD-SHELL", "pg_isready"], interval: 5, retries: 10}}
"""


def make_stack(**extra) -> Stack:
    """Create the test stack (two members, one secret)."""
    stack = Stack(name="Tool", instance_name="tool", definition=DEFINITION, **extra)
    return catalog_stacks.save_stack(stack)


def stack_nodes(stack: Stack, instance_id, name: str, start: int = 10) -> list[dict]:
    """Return the payload nodes of a drop of ``stack``, without ``stages``: the server sets them
    from ``wait_for``."""
    data = stack_data(stack, {})
    names = {
        m["key"]: name if m["key"] == stack.web else f"{name}-{m['key']}" for m in data["members"]
    }
    nodes = []
    for index, member in enumerate(data["members"]):
        src = member["node"]
        nodes.append(
            node(
                f"new-{start + index}",
                names[member["key"]],
                template="linux",
                image_reference=src["image_reference"],
                env=src["env"],
                advanced=src["advanced"],
                files=[
                    {"id": f"new-{start + 10 + index}", "name": f["name"], "path": f["path"]}
                    | {"content": f["content"], "encoding": "text", "read_only": True}
                    for f in src["files"]
                ],
                forwards=[
                    {"id": f"new-{start + 20 + index}", "node_port": f["port"]}
                    | {
                        "protocol": f["protocol"],
                        "host_port": None,
                        "description": f["description"],
                    }
                    for f in src["forwards"]
                ],
                volumes=[
                    {"id": f"new-{start + 30 + index}", "name": v["name"], "path": v["path"]}
                    for v in src["volumes"]
                ],
                stack=instance_id,
                stack_member=member["key"],
            )
        )
    return nodes


def with_stack(nodes: list[dict], instances: list[dict], links=(), version=None) -> dict:
    """Return a payload with stack instances."""
    data = payload(nodes, links, version)
    data["stacks"] = instances
    return data


class StackSaveTests(TestCase):
    """Saving a dropped stack creates the instance, its members and its secrets."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The linux app template, a lab, the stack."""
        make_templates()
        cls.user = make_user("ana")
        cls.lab = make_lab(cls.user, make_host(), name="lab1")
        cls.stack = make_stack()

    def drop(self) -> tuple[LabStack, dict]:
        """Save one instance ``tool1``; return it and the stored payload."""
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        result = save_topology(self.lab, with_stack(nodes, instances), self.user, None)
        self.assertEqual(result.validation.blocking, [])
        instance = LabStack.objects.get(pk=result.ids["new-1"])
        return instance, lab_payload(self.lab)

    def test_drop_creates_instance_members_and_secrets(self) -> None:
        """The instance, two members tied to it, one 24-character secret, encrypted."""
        instance, stored = self.drop()
        members = {n.stack_member: n for n in Node.objects.filter(stack=instance)}
        self.assertEqual(set(members), {"tool", "db"})
        self.assertEqual(members["tool"].name, "tool1")
        self.assertEqual(members["db"].name, "tool1-db")
        self.assertEqual(members["tool"].stages["create"]["wait-for"][0]["node"], "tool1-db")
        secret = instance.get_secrets()["db_password"]
        self.assertEqual(len(secret), SECRET_LENGTH)
        self.assertNotIn(secret, instance.secrets_encrypted)
        self.assertEqual(stored["stacks"][0]["name"], "tool1")
        self.assertNotIn(secret, json.dumps(stored), "the payload never carries a secret")

    def test_secrets_kept_across_saves(self) -> None:
        """A second save keeps the generated secret (the database was made with it)."""
        instance, stored = self.drop()
        before = instance.get_secrets()
        save_topology(self.lab, stored, self.user, stored["expected_version"])
        instance.refresh_from_db()
        self.assertEqual(instance.get_secrets(), before)

    def test_delete_instance_deletes_members(self) -> None:
        """A payload without the instance and its members deletes them all."""
        _instance, stored = self.drop()
        stored["stacks"] = []
        stored["nodes"] = []
        save_topology(self.lab, stored, self.user, stored["expected_version"])
        self.assertFalse(LabStack.objects.filter(lab=self.lab).exists())
        self.assertFalse(self.lab.nodes.exists())

    def assert_refused(self, data: dict, code: str, version=None) -> None:
        """The save refuses ``data`` with a blocking issue ``code``; nothing is written."""
        count = self.lab.nodes.count()
        with self.assertRaises(TopologyInvalid) as raised:
            save_topology(self.lab, data, self.user, version)
        self.assertIn(code, [issue.code for issue in raised.exception.result.blocking])
        self.assertEqual(self.lab.nodes.count(), count)

    def test_member_deleted_alone_refused(self) -> None:
        """Deleting one member alone is refused: the instance goes as a whole."""
        _instance, stored = self.drop()
        stored["nodes"] = [n for n in stored["nodes"] if n["stack_member"] != "db"]
        self.assert_refused(stored, "member_missing", stored["expected_version"])

    def test_member_renamed_refused(self) -> None:
        """A member keeps the name the instance gives it."""
        _instance, stored = self.drop()
        stored["nodes"][1]["name"] = "db"
        self.assert_refused(stored, "member_renamed", stored["expected_version"])

    def test_instance_renamed_with_its_members(self) -> None:
        """An instance can be renamed: its members take the new name in the same save."""
        _instance, stored = self.drop()
        stored["stacks"][0]["name"] = "tool9"
        for item in stored["nodes"]:
            item["name"] = (
                "tool9"
                if item["stack_member"] == self.stack.web
                else f"tool9-{item['stack_member']}"
            )
        save_topology(self.lab, stored, self.user, stored["expected_version"])
        self.assertEqual(self.lab.stacks.get().name, "tool9")
        self.assertTrue(all(n.name.startswith("tool9") for n in self.lab.nodes.all()))

    def test_instance_renamed_without_members_refused(self) -> None:
        """Renaming the instance alone leaves the members under the old name: refused."""
        _instance, stored = self.drop()
        stored["stacks"][0]["name"] = "tool9"
        self.assert_refused(stored, "member_renamed", stored["expected_version"])

    def test_link_to_member_refused(self) -> None:
        """A member has no data link."""
        nodes = [*stack_nodes(self.stack, "new-1", "tool1"), node("new-2", "r1")]
        data = with_stack(
            nodes,
            [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}],
            [link("new-3", "new-2", "e1-1", "new-10", "eth1")],
        )
        self.assert_refused(data, "stack_member_link")

    def test_unknown_member_and_disabled_stack_refused(self) -> None:
        """A member name the stack lacks; a new instance of a disabled stack."""
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        nodes[1]["stack_member"] = "cache"
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        self.assert_refused(with_stack(nodes, instances), "unknown_member")
        catalog_stacks.set_enabled(self.stack, False)
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        self.assert_refused(with_stack(nodes, instances), "stack_disabled")

    def test_plain_node_cannot_join(self) -> None:
        """A stored plain node never becomes a member."""
        _instance, stored = self.drop()
        stored["nodes"].append(node("new-5", "r1"))
        stored = save_topology(self.lab, stored, self.user, stored["expected_version"])
        data = lab_payload(self.lab)
        plain = next(n for n in data["nodes"] if n["name"] == "r1")
        plain["stack"] = data["stacks"][0]["id"]
        plain["stack_member"] = "db"
        self.assert_refused(data, "stack_changed", data["expected_version"])

    def test_payload_round_trip(self) -> None:
        """The stored payload parses back with its stacks and member fields."""
        instance, stored = self.drop()
        topology = parse_payload(stored)
        self.assertEqual([s.name for s in topology.stacks], ["tool1"])
        self.assertEqual({n.stack for n in topology.nodes}, {instance.pk})


class StackRenderTests(TestCase):
    """Placeholders are resolved for a start only, secrets never shown elsewhere."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with one saved instance."""
        make_templates()
        cls.user = make_user("ana")
        cls.lab = make_lab(cls.user, make_host(), name="lab1")
        cls.stack = make_stack()
        nodes = stack_nodes(cls.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": cls.stack.slug, "name": "tool1"}]
        save_topology(cls.lab, with_stack(nodes, instances), cls.user, None)
        cls.secret = LabStack.objects.get(lab=cls.lab).get_secrets()["db_password"]

    def test_preview_and_export_keep_placeholders(self) -> None:
        """The YAML of the Topology tab, the preview and the Export: placeholders, no secret."""
        text = render_clab_yaml(self.lab)
        self.assertIn("${node:db}", text)
        self.assertIn("${secret:db_password}", text)
        self.assertNotIn(self.secret, text)
        preview = preview_clab_yaml(self.lab, parse_payload(lab_payload(self.lab)), self.user)
        self.assertNotIn(self.secret, preview)
        archive = zipfile.ZipFile(BytesIO(export_zip(self.lab)))
        for name in archive.namelist():
            self.assertNotIn(self.secret, archive.read(name).decode(), name)

    def test_start_resolves(self) -> None:
        """The start YAML has the container name, the secret, instance and lab; wait-for."""
        text = render_clab_yaml(self.lab, resolve=True)
        self.assertIn("DB_HOST: clab-lab1-tool1-db", text)
        self.assertIn(f"DB_PASSWORD: {self.secret}", text)
        self.assertIn("WHERE: tool1@lab1", text)
        self.assertIn("healthcheck:", text)
        self.assertIn("- node: tool1-db\n", text)
        self.assertIn("stage: healthy", text)

    def test_deploy_job_seals_the_secrets(self) -> None:
        """The stored lab.deploy payload holds no secret; the daemon gets it opened."""
        stored = _deploy_payload(self.lab)
        self.assertIn(SEALED_YAML, stored)
        self.assertNotIn("yaml", stored)
        self.assertNotIn(self.secret, json.dumps(stored))
        opened = daemon_payload(stored)
        self.assertIn(f"DB_PASSWORD: {self.secret}", opened["yaml"])
        conf = next(item for item in opened["files"] if item["path"].endswith("tool.conf"))
        self.assertEqual(base64.b64decode(conf["content"]).decode(), f"password={self.secret}")

    def test_lab_without_stack_not_sealed(self) -> None:
        """A lab without stack keeps its plain YAML in the job, as before."""
        other = make_lab(self.user, self.lab.host, name="lab2")
        save_topology(other, payload([node("new-1", "r1")]), self.user, None)
        stored = _deploy_payload(other)
        self.assertIn("yaml", stored)
        self.assertNotIn(SEALED_YAML, stored)


class ResolveTests(SimpleTestCase):
    """``resolve`` alone (pure)."""

    def test_resolve(self) -> None:
        """Known placeholders replaced, unknown ones kept."""
        context = StackContext(
            instance="c1", lab="l", members={"db": "clab-l-c1-db"}, secrets={"pw": "s3"}
        )
        self.assertEqual(
            resolve("${node:db}:${secret:pw}/${instance}/${lab}", context), "clab-l-c1-db:s3/c1/l"
        )
        self.assertEqual(
            resolve("${node:x} ${HOME} ${secret:y}", context), "${node:x} ${HOME} ${secret:y}"
        )
        self.assertEqual(container_name("lab1", "tool1-db"), "clab-lab1-tool1-db")
