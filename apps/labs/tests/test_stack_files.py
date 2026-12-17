"""Stack instances in the Export and the Import of a lab (issue #3)."""

import io
import json
import zipfile

import yaml
from django.test import TestCase

from apps.catalog.services import stacks as catalog_stacks
from apps.labs.models import Lab, LabStack, Node
from apps.labs.services.clab import parse_clab_yaml
from apps.labs.services.clab_files import read_clab_zip
from apps.labs.services.configs import export_zip
from apps.labs.services.importing import import_topology
from apps.labs.services.stack_files import MANIFEST_NAME
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.test_stacks import DEFINITION, make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates, node

SETTINGS = [{"name": "asn", "label": "AS number", "default": "65000"}]


class StackExportTests(TestCase):
    """The Export writes the instance labels and ``netstudio.json``, never a secret."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with one instance ``tool1`` of the stack and a plain node ``r1``."""
        make_templates()
        cls.user = make_user("ana")
        cls.host = make_host()
        cls.stack = make_stack(instance_settings=SETTINGS)
        cls.lab = make_lab(cls.user, cls.host, name="lab1")
        nodes = [*stack_nodes(cls.stack, "new-1", "tool1"), node("new-2", "r1", template="linux")]
        instances = [{"id": "new-1", "stack": cls.stack.slug, "name": "tool1"}]
        save_topology(cls.lab, with_stack(nodes, instances), cls.user, None)
        cls.instance = LabStack.objects.get(lab=cls.lab)
        LabStack.objects.filter(pk=cls.instance.pk).update(provision_settings={"asn": "65010"})
        cls.instance.set_provision_state({"token": "kept-token-value"})
        cls.instance.save(update_fields=["provision_state_encrypted"])
        cls.secret = cls.instance.get_secrets()["db_password"]

    def archive(self, lab: Lab | None = None) -> zipfile.ZipFile:
        """Return the Export of ``lab`` (the lab of the class by default)."""
        return zipfile.ZipFile(io.BytesIO(export_zip(lab or self.lab)))

    def test_member_labels(self) -> None:
        """Each member carries stack, instance and member; a plain node has no label."""
        archive = self.archive()
        nodes = yaml.safe_load(archive.read("lab1.clab.yml"))["topology"]["nodes"]
        self.assertEqual(
            nodes["tool1"]["labels"],
            {
                "netstudio.stack": self.stack.slug,
                "netstudio.instance": "tool1",
                "netstudio.member": "tool",
            },
        )
        self.assertEqual(nodes["tool1-db"]["labels"]["netstudio.member"], "db")
        self.assertNotIn("labels", nodes["r1"])

    def test_manifest(self) -> None:
        """``netstudio.json``: the definition copy and the settings; no secret, no state."""
        archive = self.archive()
        text = archive.read(MANIFEST_NAME).decode()
        data = json.loads(text)
        self.assertEqual(data["version"], 1)
        entry = data["instances"]["tool1"]
        self.assertEqual(entry["stack"], self.stack.slug)
        self.assertEqual(entry["web"], "tool")
        self.assertEqual(entry["secret_names"], ["db_password"])
        self.assertEqual(entry["definition_members"], self.instance.definition_members)
        self.assertEqual(entry["settings"], {"asn": "65010"})
        for name in archive.namelist():
            content = archive.read(name).decode()
            self.assertNotIn(self.secret, content, name)
            self.assertNotIn("kept-token-value", content, name)

    def test_no_manifest_without_instance(self) -> None:
        """A lab without instance has no ``netstudio.json``."""
        other = make_lab(self.user, self.host, name="plain")
        save_topology(
            other, with_stack([node("new-1", "r1", template="linux")], []), self.user, None
        )
        self.assertNotIn(MANIFEST_NAME, self.archive(other).namelist())


class StackImportTests(TestCase):
    """The Import makes the instances of the Export again."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The exported zip of a lab with one instance ``tool1``."""
        make_templates()
        cls.user = make_user("ana")
        cls.host = make_host()
        cls.stack = make_stack(instance_settings=SETTINGS)
        cls.source = make_lab(cls.user, cls.host, name="lab1")
        nodes = stack_nodes(cls.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": cls.stack.slug, "name": "tool1"}]
        save_topology(cls.source, with_stack(nodes, instances), cls.user, None)
        cls.old = LabStack.objects.get(lab=cls.source)
        LabStack.objects.filter(pk=cls.old.pk).update(provision_settings={"asn": "65010"})
        cls.zip = export_zip(cls.source)

    def zip_with(self, **changes) -> bytes:
        """Return the zip of the class with files replaced (None removes one)."""
        source = zipfile.ZipFile(io.BytesIO(self.zip))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name in source.namelist():
                if name in changes:
                    continue
                archive.writestr(name, source.read(name))
            for name, content in changes.items():
                if content is not None:
                    archive.writestr(name, content)
        return out.getvalue()

    def manifest(self) -> dict:
        """The ``netstudio.json`` of the class zip."""
        return json.loads(zipfile.ZipFile(io.BytesIO(self.zip)).read(MANIFEST_NAME))

    def do_import(self, data: bytes | None = None, name: str = "copy", replace=None):
        """Import a zip (the class zip by default); return the outcome."""
        files = read_clab_zip(data or self.zip)
        return import_topology(
            files.text, files, name=name, host=self.host, owner=self.user, replace=replace
        )

    def titles(self, outcome) -> list[str]:
        """The titles of the warnings of an outcome."""
        return [notice.title for notice in outcome.warnings]

    def test_round_trip(self) -> None:
        """Same instance, definition and settings; new secrets; members, stages, volumes."""
        outcome = self.do_import()
        self.assertEqual(outcome.errors, [])
        instance = LabStack.objects.get(lab=outcome.lab)
        self.assertEqual(
            (instance.name, instance.stack, instance.web), ("tool1", self.stack, "tool")
        )
        self.assertEqual(instance.definition_members, self.old.definition_members)
        self.assertEqual(instance.provision_settings, {"asn": "65010"})
        self.assertEqual(instance.provision_state_encrypted, "")
        secret = instance.get_secrets()["db_password"]
        self.assertEqual(len(secret), 24)
        self.assertNotEqual(secret, self.old.get_secrets()["db_password"])
        members = {n.name: n for n in Node.objects.filter(lab=outcome.lab)}
        self.assertEqual(members["tool1"].stack, instance)
        self.assertEqual(members["tool1"].stack_member, "tool")
        self.assertEqual(members["tool1-db"].stack_member, "db")
        self.assertEqual(
            members["tool1"].stages,
            {"create": {"wait-for": [{"node": "tool1-db", "stage": "healthy"}]}},
        )
        self.assertEqual(
            list(members["tool1"].volumes.values_list("name", "path")), [("data", "/app/storage")]
        )
        self.assertIn("volumes: tool1 starts with empty volumes", self.titles(outcome))
        self.assertNotIn("volumes: ignored on tool1", self.titles(outcome))
        self.assertIn("Stack instance tool1 (tool)", outcome.notes)

    def test_labels_never_kept(self) -> None:
        """The instance labels are read, never kept as labels of the node, no warning."""
        outcome = self.do_import()
        for member in Node.objects.filter(lab=outcome.lab):
            self.assertNotIn("labels", member.advanced or {})
        self.assertFalse(any(t.startswith("labels:") for t in self.titles(outcome)))

    def test_definition_of_the_export(self) -> None:
        """The stack changed since the Export: the instance comes back as it was exported."""
        self.stack.definition = DEFINITION.replace(
            "  db:\n", "  cache:\n    template: linux\n  db:\n"
        )
        catalog_stacks.save_stack(self.stack)
        outcome = self.do_import()
        self.assertEqual(outcome.errors, [])
        instance = LabStack.objects.get(lab=outcome.lab)
        self.assertEqual(instance.member_keys, ["tool", "db"])

    def test_yaml_alone_takes_the_stack_today(self) -> None:
        """Without ``netstudio.json``, the stack as it is; changed members: plain nodes."""
        outcome = self.do_import(self.zip_with(**{MANIFEST_NAME: None}))
        self.assertEqual(LabStack.objects.get(lab=outcome.lab).member_keys, ["tool", "db"])
        self.stack.definition = DEFINITION.replace(
            "  db:\n", "  cache:\n    template: linux\n  db:\n"
        )
        catalog_stacks.save_stack(self.stack)
        outcome = self.do_import(self.zip_with(**{MANIFEST_NAME: None}), name="copy2")
        self.assertFalse(LabStack.objects.filter(lab=outcome.lab).exists())
        self.assertIn("Stack instance tool1 not imported", self.titles(outcome))
        detail = next(n.detail for n in outcome.warnings if n.title.startswith("Stack instance"))
        self.assertIn("cache", detail)
        self.assertIn("placeholders", detail)

    def test_disabled_or_unknown_stack(self) -> None:
        """A disabled stack, or one not in the catalog: plain nodes with a warning."""
        catalog_stacks.set_enabled(self.stack, False)
        outcome = self.do_import()
        self.assertEqual(outcome.errors, [])
        self.assertFalse(LabStack.objects.filter(lab=outcome.lab).exists())
        self.assertIn("Stack instance tool1 not imported", self.titles(outcome))
        self.assertTrue(Node.objects.filter(lab=outcome.lab, name="tool1", stack=None).exists())
        text = read_clab_zip(self.zip).text.replace(self.stack.slug, "nothing")
        result = parse_clab_yaml(text)
        self.assertNotIn("stacks", result.payload)
        self.assertTrue(any("no stack nothing" in n.detail for n in result.warnings))

    def test_bad_definition_in_manifest(self) -> None:
        """A definition of ``netstudio.json`` that does not read: plain nodes."""
        data = self.manifest()
        data["instances"]["tool1"]["definition_members"][0]["template"] = "no-such-template"
        outcome = self.do_import(self.zip_with(**{MANIFEST_NAME: json.dumps(data)}))
        self.assertFalse(LabStack.objects.filter(lab=outcome.lab).exists())
        self.assertIn("Stack instance tool1 not imported", self.titles(outcome))
        outcome = self.do_import(self.zip_with(**{MANIFEST_NAME: "not json"}), name="copy2")
        self.assertFalse(LabStack.objects.filter(lab=outcome.lab).exists())

    def test_undeclared_setting_dropped(self) -> None:
        """A setting the stack does not declare is dropped with a warning."""
        data = self.manifest()
        data["instances"]["tool1"]["settings"] = {"asn": "65020", "other": "x"}
        outcome = self.do_import(self.zip_with(**{MANIFEST_NAME: json.dumps(data)}))
        self.assertEqual(LabStack.objects.get(lab=outcome.lab).provision_settings, {"asn": "65020"})
        self.assertIn("Settings of tool1 not imported: other", self.titles(outcome))

    def test_member_missing(self) -> None:
        """A member left out of the file: the other is a plain node."""
        text = read_clab_zip(self.zip).text
        document = yaml.safe_load(text)
        del document["topology"]["nodes"]["tool1-db"]
        result = parse_clab_yaml(yaml.safe_dump(document))
        self.assertNotIn("stacks", result.payload)
        self.assertTrue(any("db are missing" in n.detail for n in result.warnings))

    def test_replace_keeps_the_instance(self) -> None:
        """Import of the lab's own Export: same instance row, secrets kept."""
        secret = self.old.get_secrets()["db_password"]
        outcome = self.do_import(replace=self.source)
        self.assertEqual(outcome.errors, [])
        instance = LabStack.objects.get(lab=self.source)
        self.assertEqual(instance.pk, self.old.pk)
        self.assertEqual(instance.get_secrets()["db_password"], secret)
        self.assertEqual(outcome.removed, [])

    def test_replace_adds_an_instance(self) -> None:
        """Into a lab without the instance: a new one, with new secrets."""
        other = make_lab(self.user, self.host, name="other")
        save_topology(
            other, with_stack([node("new-1", "r1", template="linux")], []), self.user, None
        )
        outcome = self.do_import(replace=other)
        self.assertEqual(outcome.errors, [])
        instance = LabStack.objects.get(lab=other)
        self.assertEqual(instance.name, "tool1")
        self.assertEqual(outcome.removed, ["r1"])

    def test_replace_old_export_keeps_the_instance(self) -> None:
        """An Export without instance labels (older): the members stay in their instance."""
        files = read_clab_zip(self.zip)
        document = yaml.safe_load(files.text)
        for spec in document["topology"]["nodes"].values():
            spec.pop("labels", None)
        data = self.zip_with(**{"lab1.clab.yml": yaml.safe_dump(document), MANIFEST_NAME: None})
        outcome = self.do_import(data, replace=self.source)
        self.assertEqual(outcome.errors, [])
        self.assertEqual(LabStack.objects.get(lab=self.source).pk, self.old.pk)
