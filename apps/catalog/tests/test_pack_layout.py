"""Tests of the pack page and stack page layout: files grouped by the
request that sends them, the summary of a pack's steps, where a pack runs, upload of several
files, the Provisioning tab of the stack page."""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Stack
from apps.catalog.models.pack import MAX_FILE_SIZE
from apps.catalog.services import pack_layout, packs
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_packs import make_pack
from apps.catalog.tests.test_stacks import make_stack

STEPS = [
    {"type": "http", "method": "POST", "path": "/t", "name": "Transform a", "body": "{}"},
    {"type": "http", "method": "POST", "path": "/t", "name": "Transform b", "body": "{}"},
    {"type": "http", "method": "POST", "path": "/m", "name": "Model x", "file": "x.json"},
    {"type": "http", "method": "POST", "path": "/m", "name": "Model y", "file": "y.json"},
    {
        "type": "foreach",
        "each": "routers",
        "name": "Subscriptions",
        "steps": [
            {"type": "http", "method": "POST", "path": "/s", "body": '{"a": ${filejson:s.json}}'}
        ],
    },
]


class LayoutTests(TestCase):
    """What the pack page and the stack page read from a pack."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A stack with one own step, and a pack with files used and unused."""
        cls.stack = make_stack()
        Stack.objects.filter(pk=cls.stack.pk).update(steps=[{"type": "wait", "container": "c"}])
        cls.stack.refresh_from_db()
        cls.pack = make_pack("Kit", stacks=[cls.stack], steps=STEPS)
        for name in ("x.json", "y.json", "s.json", "left.txt"):
            packs.put_file(cls.pack, name, b"{}")

    def test_files_grouped_by_request(self) -> None:
        """Each file under the request that sends or reads it; the others apart."""
        layout = pack_layout.file_groups(self.pack)
        groups = {(g["verb"], g["path"]): g for g in layout["groups"]}
        models = groups[("POST", "/m")]
        self.assertEqual([e["file"].name for e in models["files"]], ["x.json", "y.json"])
        self.assertEqual(models["steps"], ["3", "4"])
        self.assertEqual(models["word"], "Model")
        self.assertEqual(groups[("POST", "/s")]["steps"], ["5.1"])
        self.assertEqual([f.name for f in layout["unused"]], ["left.txt"])
        self.assertEqual(layout["total"], 4)

    def test_step_summary(self) -> None:
        """Runs of the same request and loops in a few words."""
        self.assertEqual(
            [s["text"] for s in pack_layout.step_summary(STEPS)],
            ["2 × Transform", "2 × Model", "each router: Subscriptions · 1 step"],
        )
        self.assertEqual(pack_layout.step_summary("nope"), [])

    def test_where_it_runs(self) -> None:
        """Not applied: after what the stack runs now; applied: after the packs before it."""
        [row] = pack_layout.where_it_runs(self.pack)
        self.assertEqual((row["applied"], row["start"], row["end"]), (False, 2, 6))
        other = make_pack(
            "Before", stacks=[self.stack], steps=[{"type": "wait", "container": "c"}] * 3
        )
        packs.set_stack_packs(self.stack, [other.pk, self.pack.pk])
        [row] = pack_layout.where_it_runs(self.pack)
        self.assertEqual((row["applied"], row["start"], row["end"]), (True, 5, 9))


class PagesTests(TestCase):
    """The pack page groups, the upload of several files, the stack Provisioning tab."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a stack and a pack written for it."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.stack = make_stack()
        cls.pack = make_pack("Kit", stacks=[cls.stack], steps=STEPS)
        packs.put_file(cls.pack, "x.json", b"{}")

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_pack_page_shows_groups_and_where_it_runs(self) -> None:
        """The files under their request, and the stacks it runs on."""
        page = self.client.get(reverse("packs:detail", args=[self.pack.pk]))
        self.assertContains(page, "pk-group")
        self.assertContains(page, "Model x")
        self.assertContains(page, 'id="pack-runs"')
        self.assertContains(page, "would run from step 1")
        self.assertContains(page, 'type="file" name="file" id="pack-upload-file" multiple')

    def test_upload_several_files(self) -> None:
        """Several files at once keep their own names; one too big is refused alone."""
        url = reverse("packs:file-upload", args=[self.pack.pk])
        response = self.client.post(
            url,
            {"file": [SimpleUploadedFile("a.json", b"1"), SimpleUploadedFile("x.json", b"2")]},
            follow=True,
        )
        self.assertContains(response, "Files 1 added, 1 replaced")
        self.assertEqual(bytes(self.pack.files.get(name="x.json").content), b"2")
        self.assertTrue(self.pack.files.filter(name="a.json").exists())
        bad = self.client.post(
            url,
            {
                "file": [
                    SimpleUploadedFile("big.bin", b"0" * (MAX_FILE_SIZE + 1)),
                    SimpleUploadedFile("c.json", b"3"),
                ]
            },
            follow=True,
        )
        self.assertContains(bad, "big.bin: a pack file is at most 10 MB.")
        self.assertContains(bad, "Files 1 added")
        self.assertFalse(self.pack.files.filter(name="big.bin").exists())
        self.assertTrue(self.pack.files.filter(name="c.json").exists())

    def test_stack_page_has_the_provisioning_tab(self) -> None:
        """Tabs, the sequence (no pack listed), the values and the last runs."""
        page = self.client.get(reverse("stacks:detail", args=[self.stack.pk]))
        self.assertContains(page, 'id="stack-tabs"')
        self.assertContains(page, 'data-tab="provisioning"')
        self.assertContains(page, 'id="steps-values"')
        self.assertContains(page, 'id="stack-last-runs"')
        self.assertNotContains(page, "2 × Transform")


class HttpDetailTests(TestCase):
    """An opened http step on the Steps tab of a pack."""

    def test_a_json_body_is_indented(self) -> None:
        step = {
            "type": "http",
            "name": "Transform demo_vpn_mbps_to_kbps",
            "method": "post",
            "path": "/api/v1/transforms",
            "accept": [422],
            "body": '{"name": "demo_vpn_mbps_to_kbps", "expression": "return int(value) * 1000"}',
        }
        detail = pack_layout.http_detail(step)
        self.assertEqual((detail["verb"], detail["target"]), ("POST", "/api/v1/transforms"))
        self.assertEqual(detail["accept"], ["2xx", "422"])
        self.assertEqual(
            detail["body"],
            '{\n  "name": "demo_vpn_mbps_to_kbps",\n  "expression": "return int(value) * 1000"\n}',
        )
        self.assertEqual(detail["other"], "")

    def test_a_body_that_is_not_json_is_kept_as_written(self) -> None:
        step = {"type": "http", "path": "/x", "body": "${filejson:models/a.json}", "keep": []}
        detail = pack_layout.http_detail(step)
        self.assertEqual(detail["verb"], "GET")
        self.assertEqual(detail["accept"], ["2xx"])
        self.assertEqual(detail["body"], "${filejson:models/a.json}")
        self.assertEqual(detail["other"], '{\n  "keep": []\n}')

    def test_a_body_given_as_an_object_is_indented(self) -> None:
        detail = pack_layout.http_detail({"type": "http", "body": {"a": 1}})
        self.assertEqual(detail["body"], '{\n  "a": 1\n}')

    def test_the_steps_table_shows_it(self) -> None:
        from django.template.loader import render_to_string

        step = {"type": "http", "method": "POST", "path": "/api", "accept": [422], "body": "{}"}
        row = pack_layout.step_row("c", "1", step, {})
        html = render_to_string("pack/partials/git_step.html", {"row": row})
        self.assertIn('<dl class="pg-http">', html)
        self.assertIn('<span class="badge--soft ns-mono">422</span>', html)
        self.assertNotIn('"accept"', html)
