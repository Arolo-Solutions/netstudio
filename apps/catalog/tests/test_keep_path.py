"""The Keep tester of the steps editor: what a kept path gives on an example answer, with the
rule the daemon runs (tests/rules/keep-paths.json, shared with daemon/internal/jobs)."""

import json
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.services import keep_path
from apps.catalog.tests.images.factories import make_user

CASES = Path(settings.BASE_DIR) / "tests" / "rules" / "keep-paths.json"
ANSWER = '{"items": [{"id": 40, "hostname": "p1"}, {"id": 41, "hostname": "pe1"}], "total": 2}'


class KeepPathCasesTests(SimpleTestCase):
    """The cases the Go test replays too: the tester and the run read a path the same way."""

    def test_shared_cases(self) -> None:
        cases = json.loads(CASES.read_text())["cases"]
        self.assertTrue(cases)
        for case in cases:
            with self.subTest(path=case["path"], answer=case["answer"]):
                value, found = keep_path.read(keep_path.decode(case["answer"]), case["path"])
                if case["value"] is None:
                    self.assertFalse(found, value)
                else:
                    self.assertEqual((value, found), (case["value"], True))


class KeepTesterTests(SimpleTestCase):
    """What the tester says of each kept value, and the options the example gives the sentence
    (was steps-editor.js evalPath and exampleOptions)."""

    def test_results(self) -> None:
        keeps = [
            {"name": "id", "from": "$.items[?hostname=pe1].id"},
            {"name": "guess", "from": "$.items[?hostname=${router:name}].id"},
            {"name": "total", "from": "$.total", "secret": True},
            {"name": "none", "from": "$.items[?hostname=zz].id"},
            {"name": "out", "from": "stdout"},
            {"name": "", "from": "$.total"},
        ]
        result = keep_path.try_keeps(ANSWER, keeps)
        self.assertEqual(result["error"], "")
        self.assertEqual(
            result["results"],
            [
                {"name": "id", "ok": True, "value": "41", "placeholder": "", "matched": ""},
                {
                    "name": "guess",
                    "ok": True,
                    "value": "40",
                    "placeholder": "${router:name}",
                    "matched": "p1",
                },
                {
                    "name": "total",
                    "ok": True,
                    "value": "••••••••",
                    "placeholder": "",
                    "matched": "",
                },
                {
                    "name": "none",
                    "ok": False,
                    "why": "$.items[?hostname=zz].id is not in this answer.",
                },
                {
                    "name": "out",
                    "ok": False,
                    "why": "Only a path of the answer ($.…) is tried here.",
                },
            ],
        )
        self.assertEqual(keep_path.try_keeps("nope", keeps)["error"], "The example is not JSON.")
        self.assertEqual(
            keep_path.try_keeps("  ", keeps), {"error": "", "results": [], "lists": []}
        )

    def test_options(self) -> None:
        """The lists of the example (paths of arrays, '' the answer itself) with the fields of
        their first item, and the objects with their plain fields."""
        doc = keep_path.decode(
            '{ "items": [ { "id": 41, "hostname": "pe1" } ], "total-pages": 1,'
            ' "meta": {"a": 1, "b": [ {"z": 1} ]} }'
        )
        options = keep_path.example_options(doc)
        self.assertEqual(options["lists"], ["items", "meta.b"])
        self.assertEqual(options["fields"], {"items": ["id", "hostname"], "meta.b": ["z"]})
        self.assertEqual(options["object_fields"], {"": ["total-pages"], "meta": ["a"]})
        bare = keep_path.example_options(keep_path.decode('[ {"id": "a", "name": "x"} ]'))
        self.assertEqual((bare["lists"], bare["fields"]), ([""], {"": ["id", "name"]}))


class StepKeepViewTests(TestCase):
    """``POST /packs/step-keep``: the partial under the example answer of the Keep tab."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def post(self, **data: str):
        return self.client.post(reverse("packs:step-keep"), data, HTTP_HX_REQUEST="true")

    def test_partial(self) -> None:
        keeps = json.dumps([{"name": "id", "from": "$.items[?hostname=${router:name}].id"}])
        page = self.post(example=ANSWER, keep=keeps, prefix="se-keep-ab12")
        self.assertContains(
            page,
            'When ${router:name} is p1 (the first item), <b class="ns-mono">id = 40</b>',
        )
        self.assertContains(page, '<datalist id="se-keep-ab12-lists"><option value="items">')
        self.assertContains(page, '<datalist id="se-keep-ab12-fields-items">')
        self.assertContains(page, '<option value="hostname">')
        self.assertContains(page, '<datalist id="se-keep-ab12-objects"></datalist>')
        self.assertContains(page, '<datalist id="se-keep-ab12-ofields-"><option value="total">')
        bad = self.post(example="{", keep=keeps, prefix="x")
        self.assertContains(bad, "The example is not JSON.")
        odd = self.post(example=ANSWER, keep="[oops", prefix='"><b>')
        self.assertContains(odd, 'id="se-keep-lists"')
        self.assertNotContains(odd, "<b>")

    def test_administrators_only(self) -> None:
        """A lab user gets a 403; the pages give the editor the address."""
        page = self.client.get(reverse("stacks:new"))
        self.assertContains(page, f'data-steps-keep-url="{reverse("packs:step-keep")}"')
        page = self.client.get(reverse("packs:new"))
        self.assertContains(page, f'data-steps-keep-url="{reverse("packs:step-keep")}"')
        self.client.force_login(make_user("lab", Role.LAB_USER))
        self.assertEqual(self.post(example="{}", keep="[]").status_code, 403)
