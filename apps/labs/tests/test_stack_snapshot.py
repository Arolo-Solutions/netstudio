"""Stack instances follow the definition they were dropped with.

Editing a used stack, disabling it, a copy of the lab, the secrets decrypted only for a start,
the container name length, the stages set by the server, and the studio save endpoint.
"""

import json

from django.test import TestCase
from django.urls import reverse

from apps.catalog.services import stacks as catalog_stacks
from apps.labs.models import LabStack, Node
from apps.labs.services.clab import preview_clab_yaml
from apps.labs.services.duplicate import duplicate_lab
from apps.labs.services.topology import (
    TopologyInvalid,
    lab_payload,
    parse_payload,
    save_topology,
    validate,
)
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.test_stacks import DEFINITION, make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates
from apps.operations.services.labs import LabActionRefused, _check_valid, _deploy_payload

#: The test stack after an edit: db renamed postgres, a cache added, web moved to cache.
EDITED = DEFINITION.replace("  db:\n", "  postgres:\n").replace("${node:db}", "${node:postgres}")
EDITED = EDITED.replace("wait_for: [db]", "wait_for: [postgres]").replace("web: tool", "web: cache")
EDITED += '  cache:\n    template: linux\n    forwards: ["6379/tcp"]\n'


class SnapshotTests(TestCase):
    """A lab with instance ``tool1``, then its stack is edited or disabled."""

    def setUp(self) -> None:
        """Templates, owner, lab with one instance."""
        make_templates()
        self.owner = make_user("ana")
        self.host = make_host()
        self.lab = make_lab(self.owner, self.host, name="lab1")
        self.stack = make_stack()
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        save_topology(self.lab, with_stack(nodes, instances), self.owner, None)
        self.instance = LabStack.objects.get(lab=self.lab)

    def edit_stack(self) -> None:
        """Rename db, add a member, move web: the stack checks pass, members change."""
        self.stack.definition = EDITED
        catalog_stacks.save_stack(self.stack)
        self.assertEqual(self.stack.member_keys, ["tool", "postgres", "cache"])

    def test_snapshot_taken_at_creation(self) -> None:
        """The instance keeps web, secret names and members of the definition it came from."""
        self.assertEqual(self.instance.web, "tool")
        self.assertEqual(self.instance.secret_names, ["db_password"])
        self.assertEqual(self.instance.member_keys, ["tool", "db"])

    def test_edited_stack_does_not_lock_the_lab(self) -> None:
        """After the edit, the lab validates, saves, renders its start and duplicates."""
        self.edit_stack()
        self.assertEqual(validate(self.lab).blocking, [])
        stored = lab_payload(self.lab)
        stored["nodes"][0]["cpu"] = 1.5
        save_topology(self.lab, stored, self.owner, stored["expected_version"])
        _check_valid(self.lab)  # the start check passes
        self.assertIn("yaml_encrypted", _deploy_payload(self.lab))
        copy = duplicate_lab(self.lab, name="lab1-copy", host=self.host, user=self.owner)
        instance = LabStack.objects.get(lab=copy)
        self.assertEqual(instance.member_keys, ["tool", "db"], "the copy keeps the snapshot")
        self.assertNotEqual(
            instance.get_secrets()["db_password"], self.instance.get_secrets()["db_password"]
        )
        names = set(copy.nodes.values_list("name", flat=True))
        self.assertEqual(names, {"tool1", "tool1-db"})

    def test_duplicate_keeps_settings_and_login(self) -> None:
        """The copy of an instance keeps its provisioning settings and its login, not its
        provisioning state."""
        self.instance.provision_settings = {"org": "acme"}
        self.instance.login_username = "trainer"
        self.instance.login_password = "s3cret"
        self.instance.set_provision_state({"token": "abc"})
        self.instance.save()
        copy = duplicate_lab(self.lab, name="lab1-copy", host=self.host, user=self.owner)
        instance = LabStack.objects.get(lab=copy)
        self.assertEqual(instance.provision_settings, {"org": "acme"})
        self.assertEqual((instance.login_username, instance.login_password), ("trainer", "s3cret"))
        self.assertEqual(instance.get_provision_state(), {})

    def test_new_drop_follows_the_edited_stack(self) -> None:
        """An instance dropped after the edit takes the new definition."""
        self.edit_stack()
        stored = lab_payload(self.lab)
        stored["nodes"] += stack_nodes(self.stack, "new-2", "tool2", start=40)
        stored["stacks"].append({"id": "new-2", "stack": self.stack.slug, "name": "tool2"})
        save_topology(self.lab, stored, self.owner, stored["expected_version"])
        names = set(self.lab.nodes.filter(stack__name="tool2").values_list("name", flat=True))
        self.assertEqual(names, {"tool2-tool", "tool2-postgres", "tool2"})

    def test_duplicate_with_disabled_stack(self) -> None:
        """A disabled stack keeps its instances, a copy of the lab too (as templates)."""
        catalog_stacks.set_enabled(self.stack, False)
        copy = duplicate_lab(self.lab, name="lab1-copy", host=self.host, user=self.owner)
        self.assertEqual(LabStack.objects.filter(lab=copy).count(), 1)
        # A new drop of the disabled stack is still refused.
        stored = lab_payload(self.lab)
        stored["nodes"] += stack_nodes(self.stack, "new-2", "tool2", start=40)
        stored["stacks"].append({"id": "new-2", "stack": self.stack.slug, "name": "tool2"})
        with self.assertRaises(TopologyInvalid) as raised:
            save_topology(self.lab, stored, self.owner, stored["expected_version"])
        self.assertIn("stack_disabled", [i.code for i in raised.exception.result.blocking])

    def test_stages_set_by_the_server(self) -> None:
        """A member gets wait-for healthy from wait_for, whatever the payload sent."""
        tool = Node.objects.get(lab=self.lab, name="tool1")
        db = Node.objects.get(lab=self.lab, name="tool1-db")
        self.assertEqual(
            tool.stages, {"create": {"wait-for": [{"node": "tool1-db", "stage": "healthy"}]}}
        )
        self.assertEqual(db.stages, {})

    def test_secrets_not_decrypted_on_save_or_preview(self) -> None:
        """A secret that cannot be decrypted breaks neither the save nor the preview; the
        start says why."""
        LabStack.objects.filter(pk=self.instance.pk).update(secrets_encrypted="broken")
        stored = lab_payload(self.lab)
        save_topology(self.lab, stored, self.owner, stored["expected_version"])
        preview_clab_yaml(self.lab, parse_payload(lab_payload(self.lab)), self.owner)
        with self.assertRaises(LabActionRefused) as raised:
            _check_valid(self.lab)
        self.assertIn("tool1 cannot be decrypted", str(raised.exception))


class ContainerNameTests(TestCase):
    """``${node:x}`` resolves to ``clab-<lab>-<node>``: one DNS label of 63 at most (fix 6)."""

    def test_long_lab_name_refused(self) -> None:
        """A lab name that makes a member container name over 63 is refused at save."""
        make_templates()
        owner = make_user("ana")
        lab = make_lab(owner, make_host(), name="a" * 50)
        stack = make_stack()
        nodes = stack_nodes(stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": stack.slug, "name": "tool1"}]
        with self.assertRaises(TopologyInvalid) as raised:
            save_topology(lab, with_stack(nodes, instances), owner, None)
        issue = next(
            i for i in raised.exception.result.blocking if i.code == "container_name_too_long"
        )
        self.assertIn(f"lab {lab.name}", issue.message)
        self.assertIn("tool1-db", issue.message)


class StudioSaveEndpointTests(TestCase):
    """``PUT /labs/<id>/topology`` with a dropped stack, as the studio sends it."""

    def test_put_with_stacks(self) -> None:
        """The answer maps the instance client id; the instance and members exist."""
        make_templates()
        owner = make_user("ana")
        lab = make_lab(owner, make_host(), name="lab1")
        stack = make_stack()
        self.client.force_login(owner)
        body = with_stack(
            stack_nodes(stack, "new-1", "tool1"),
            [{"id": "new-1", "stack": stack.slug, "name": "tool1"}],
        )
        response = self.client.put(
            reverse("labs:topology", args=[lab.pk]),
            json.dumps(body),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        instance = LabStack.objects.get(lab=lab)
        self.assertEqual(data["ids"]["new-1"], instance.pk)
        self.assertEqual(data["topology"]["stacks"][0]["name"], "tool1")
        self.assertNotIn(instance.get_secrets()["db_password"], response.content.decode())
