"""Import into an existing lab through REST and MCP, on the service and rules of the Import of
the lab menu (``LabCrud.import_into``): write access, a running lab takes port forward and
configuration changes only, and a dry run answers what the file changes."""

from apps.api.tests.fixtures import ApiFixture
from apps.labs.models import Lab, PortForward

#: A port forward added to spine1 by the file.
FORWARD = "      memory: 4096MB\n      ports:\n        - 830/tcp\n    spine1:"


class ImportIntoTests(ApiFixture):
    """``POST /labs/<id>/import`` and ``import_lab`` with ``replace``."""

    def setUp(self) -> None:
        """The clab file of the two-router lab."""
        super().setUp()
        self.text = self.api().get(self.lab_path("/clab.yml")).content.decode()
        self.path = self.lab_path("/import")

    def with_forward(self) -> str:
        """The file with a port forward added to leaf1 (the first node of the file)."""
        return self.text.replace("      memory: 4096MB\n    spine1:", FORWARD, 1)

    def without_leaf(self) -> str:
        """The file without leaf1 and its link."""
        lines = self.text.split("\n")
        start = lines.index("    leaf1:")
        kept = lines[:start] + lines[start + 5 :]
        return "\n".join(line for line in kept if "leaf1" not in line).replace(
            "  links:\n", "  links: []\n"
        )

    def test_dry_run_then_import(self) -> None:
        """A writer previews the file (nothing written), then imports it."""
        preview = self.api("carol").post(self.path, {"text": self.without_leaf(), "dry_run": True})
        self.assertEqual(preview.status_code, 200, preview.content)
        body = preview.json()
        self.assertTrue(body["ok"] and body["dry_run"], body)
        self.assertIn("Node removed: leaf1", body["changes"])
        self.assertTrue(self.lab.nodes.filter(name="leaf1").exists())
        done = self.api("carol").post(self.path, {"text": self.without_leaf()})
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["removed"], ["leaf1"])
        self.assertFalse(self.lab.nodes.filter(name="leaf1").exists())

    def test_running_lab_takes_forwards_only(self) -> None:
        """As the page: a forward is imported into a running lab (pending), a node removed
        asks to stop it first; REST replace and MCP follow the same rule."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        stop = self.api().post(self.path, {"text": self.without_leaf(), "dry_run": True}).json()
        self.assertTrue(stop["needs_stop"], stop)
        refused = self.api().post(self.path, {"text": self.without_leaf()})
        self.assertEqual(refused.status_code, 422, refused.content)
        self.assertTrue(self.lab.nodes.filter(name="leaf1").exists())
        tool = self.mcp().tool(
            "import_lab", replace=self.lab.pk, text=self.with_forward(), dry_run=True
        )
        self.assertFalse(tool["isError"], tool)
        self.assertFalse(tool["structuredContent"]["needs_stop"])
        replaced = self.api().post(
            "labs/import", {"replace": self.lab.pk, "text": self.with_forward()}
        )
        self.assertEqual(replaced.status_code, 201, replaced.content)
        rule = PortForward.objects.get(lab=self.lab, node_port=830)
        self.assertEqual(rule.status, PortForward.Status.PENDING_ADD)

    def test_refusals(self) -> None:
        """A read share and a read token are refused, a stranger does not see the lab, a lab
        in an operation is a conflict."""
        body = {"text": self.without_leaf()}
        self.assertEqual(self.api("bob").post(self.path, body).status_code, 403)
        self.assertEqual(self.api("reader").post(self.path, body).status_code, 403)
        self.assertEqual(self.api("sam").post(self.path, body).status_code, 404)
        tool = self.mcp("bob").tool("import_lab", replace=self.lab.pk, text=body["text"])
        self.assertTrue(tool["isError"], tool)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        busy = self.api().post(self.path, body)
        self.assertEqual(busy.status_code, 409, busy.content)
        self.assertEqual(busy.json()["error"]["code"], "refused")
        self.assertEqual(self.lab.nodes.count(), 2)

    def test_errors(self) -> None:
        """No file, a dry run without replace, and a file that is not a topology."""
        self.assertEqual(self.api().post(self.path, {"dry_run": True}).status_code, 400)
        no_lab = self.mcp().tool("import_lab", text=self.text, dry_run=True)
        self.assertEqual(no_lab["structuredContent"]["error"]["code"], "bad_request")
        broken = self.api().post(self.path, {"text": "name: x\ntopology: 3\n"})
        self.assertEqual(broken.status_code, 422, broken.content)
