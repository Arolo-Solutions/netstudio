"""Import that replaces an existing lab."""

import yaml
from django.test import TestCase

from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, LabStack, Node, NodeConfig, PortForward
from apps.labs.services.clab import ImportResult, render_clab_yaml, startup_file_paths
from apps.labs.services.configs import add_version
from apps.labs.services.importing import import_topology
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates
from apps.labs.tests.topology_data import node as payload_node

FILE = """
name: other-name
mgmt:
  network: clab-mgmt
  ipv4-subnet: 172.31.0.0/24
topology:
  nodes:
    r1:
      kind: nokia_srlinux
      mgmt-ipv4: 172.31.0.21
      ports:
        - "20010:22"
        - "20011:57400"
      startup-config: |
        set / system name host-name r1-new
    r3:
      kind: nokia_srlinux
      ports:
        - "20020:22"
  links:
    - endpoints: ["r1:e1-1", "r3:e1-1"]
"""


class ReplaceTests(TestCase):
    """A stopped lab with r1 (a saved version, two rules) and r2, shared with a reader."""

    def setUp(self) -> None:
        templates = make_templates()
        self.owner = make_user("ana")
        self.host = make_host()
        Host.objects.filter(pk=self.host.pk).update(port_range_start=20000, port_range_end=20999)
        self.host.refresh_from_db()
        self.lab = make_lab(
            self.owner, self.host, name="dc", state=Lab.State.STOPPED, mgmt_subnet="172.20.5.0/24"
        )
        self.r1 = make_node(
            self.lab, templates["srl"], "r1", mgmt_mode="fixed", mgmt_ipv4="172.20.5.21"
        )
        self.r2 = make_node(self.lab, templates["srl"], "r2")
        self.v1 = add_version(self.r1, b"set / system name host-name r1\n", "manual", self.owner)
        PortForward.objects.create(lab=self.lab, node=self.r1, node_port=22, host_port=20010)
        PortForward.objects.create(lab=self.lab, node=self.r1, node_port=830, host_port=20012)
        self.reader = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=self.reader, access=LabShare.Access.READ)

    def replace(self, text: str = FILE):
        return import_topology(
            text, None, name="ignored", host=None, owner=self.owner, replace=self.lab
        )

    def test_same_lab_same_rows(self) -> None:
        """The lab keeps its id, name, subnet and share; r1 keeps its row, versions and the host
        port of its SSH rule (20010, which the lab itself used); r2 goes; r3 comes."""
        outcome = self.replace()
        self.assertEqual(outcome.errors, [])
        self.assertEqual(outcome.lab.pk, self.lab.pk)
        self.assertEqual(outcome.removed, ["r2"])
        self.assertIn("Removed (not in the file): r2", outcome.notes)
        lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual((lab.name, lab.mgmt_subnet), ("dc", "172.20.5.0/24"))
        self.assertTrue(LabShare.objects.filter(lab=lab, user=self.reader).exists())
        self.assertEqual(sorted(lab.nodes.values_list("name", flat=True)), ["r1", "r3"])
        r1 = lab.nodes.get(name="r1")
        self.assertEqual(r1.pk, self.r1.pk)
        self.assertEqual(r1.mgmt_ipv4, "172.20.5.21")
        versions = list(NodeConfig.objects.filter(node=r1).order_by("version"))
        self.assertEqual([v.origin for v in versions], ["manual", "import"])
        self.assertIn("r1-new", versions[-1].content)
        rules = sorted(r1.port_forwards.values_list("node_port", "host_port"))
        self.assertEqual(rules, [(22, 20010), (57400, 20011)])
        self.assertEqual(lab.links.count(), 1)
        r3 = lab.nodes.get(name="r3")
        self.assertEqual(list(r3.port_forwards.values_list("host_port", flat=True)), [20020])

    def test_matched_nodes_keep_license_icon_and_startup_choice(self) -> None:
        """The file has no license and no icon: r1 and r2 keep theirs. r2, with no
        startup-config in the file, keeps its chosen version; r1 boots the one of the file."""
        r2_v1 = add_version(
            self.r2, b"set / system name host-name r2\n", "manual", self.owner
        ).config
        add_version(self.r2, b"set / system name host-name r2-v2\n", "manual", self.owner)
        for node in (self.r1, self.r2):
            node.refresh_from_db()
            node.set_license(f"license of {node.name}", f"{node.name}.lic")
            node.icon = "firewall"
            node.save()
        Node.objects.filter(pk=self.r1.pk).update(
            startup_choice=Node.StartupChoice.VERSION, startup_version=self.v1.config
        )
        Node.objects.filter(pk=self.r2.pk).update(
            startup_choice=Node.StartupChoice.VERSION, startup_version=r2_v1
        )
        text = FILE.replace("    r3:\n", "    r2:\n      kind: nokia_srlinux\n    r3:\n")
        outcome = self.replace(text)
        self.assertEqual(outcome.errors, [])
        r1, r2 = Node.objects.get(pk=self.r1.pk), Node.objects.get(pk=self.r2.pk)
        for node in (r1, r2):
            self.assertEqual(node.get_license(), f"license of {node.name}")
            self.assertEqual(node.license_filename, f"{node.name}.lic")
            self.assertEqual(node.icon, "firewall")
        self.assertEqual((r2.startup_choice, r2.startup_version), ("version", r2_v1))
        self.assertEqual(r1.startup_choice, Node.StartupChoice.LATEST)

    def test_port_of_another_lab_is_reallocated(self) -> None:
        """A host port of another lab stays taken: the rule gets another one."""
        other = make_lab(self.owner, self.host, name="other")
        make_node(other, self.r1.template, "x1")
        PortForward.objects.create(lab=other, node=other.nodes.get(), node_port=22, host_port=20020)
        outcome = self.replace()
        r3 = Node.objects.get(lab=self.lab, name="r3")
        self.assertNotEqual(list(r3.port_forwards.values_list("host_port", flat=True)), [20020])
        self.assertTrue(
            any("20020" in note.title or "20020" in note.detail for note in outcome.warnings)
        )

    def test_running_lab_refused(self) -> None:
        """A running lab takes no node change (stop it first); a lab in
        an operation takes nothing; nothing changes."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        outcome = self.replace()
        self.assertIsNone(outcome.lab)
        self.assertIn("stop it", outcome.errors[0].detail)
        self.assertEqual(Node.objects.filter(lab=self.lab).count(), 2)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        outcome = self.replace()
        self.assertIn("is deploying", outcome.errors[0].title)

    def test_bad_file_changes_nothing(self) -> None:
        """A file that cannot be read leaves the lab as it was."""
        outcome = self.replace("name: x\ntopology: {}\n")
        self.assertIsNone(outcome.lab)
        self.assertTrue(outcome.errors)
        self.assertEqual(Node.objects.filter(lab=self.lab).count(), 2)
        self.assertIsInstance(ImportResult, type)

    def test_dialog(self) -> None:
        """The Import dialog offers the labs the user can edit, and replaces the one picked."""
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.urls import reverse

        from apps.labs.tests.helpers import HTMX

        self.client.force_login(self.owner)
        page = self.client.get(reverse("labs:import"), **HTMX)
        self.assertContains(page, "Replace a lab")
        self.assertContains(page, f'value="{self.lab.pk}"')
        upload = SimpleUploadedFile("lab.clab.yml", FILE.encode(), "application/x-yaml")
        response = self.client.post(
            reverse("labs:import"), {"file": upload, "replace": self.lab.pk}, **HTMX
        )
        self.assertEqual(response.status_code, 204, response.content[:400])
        self.assertEqual(
            sorted(Node.objects.filter(lab=self.lab).values_list("name", flat=True)), ["r1", "r3"]
        )
        # A user who can edit no lab gets no choice (the field is not shown).
        self.client.force_login(self.reader)
        page = self.client.get(reverse("labs:import"), **HTMX)
        self.assertNotContains(page, "Replace a lab", status_code=page.status_code)


class ReplaceStackTests(TestCase):
    """A stopped lab with a stack instance ``tool1`` (two members) and a router."""

    def setUp(self) -> None:
        make_templates()
        self.owner = make_user("ana")
        self.host = make_host()
        self.lab = make_lab(self.owner, self.host, name="lab1")
        self.stack = make_stack()
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        nodes.append(payload_node("new-99", "r1"))
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        save_topology(self.lab, with_stack(nodes, instances), self.owner, None)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        self.instance = LabStack.objects.get(lab=self.lab)

    def replace(self, text: str):
        return import_topology(
            text, None, name="ignored", host=None, owner=self.owner, replace=self.lab
        )

    def test_own_export_imports_back(self) -> None:
        """The export of the lab imports back into it: the instance and its members stay."""
        members = dict(self.lab.nodes.filter(stack=self.instance).values_list("name", "pk"))
        text = render_clab_yaml(self.lab, startup_file_paths(self.lab))
        outcome = self.replace(text)
        self.assertEqual(outcome.errors, [])
        self.assertEqual(LabStack.objects.get(lab=self.lab).pk, self.instance.pk)
        kept = dict(self.lab.nodes.filter(stack=self.instance).values_list("name", "pk"))
        self.assertEqual(kept, members)
        self.assertTrue(self.lab.nodes.filter(name="r1", stack__isnull=True).exists())

    def test_file_without_the_instance_removes_it(self) -> None:
        """A file without the members of the instance: the instance goes with them."""
        text = render_clab_yaml(self.lab, startup_file_paths(self.lab))
        document = yaml.safe_load(text)
        nodes = document["topology"]["nodes"]
        document["topology"]["nodes"] = {"r1": nodes["r1"]}
        outcome = self.replace(yaml.safe_dump(document))
        self.assertEqual(outcome.errors, [])
        self.assertFalse(LabStack.objects.filter(lab=self.lab).exists())
        self.assertEqual(list(self.lab.nodes.values_list("name", flat=True)), ["r1"])
