"""The live check of the steps editor: the problems of each step, from the checks of the save."""

import json

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.services import packs, steps_check, steps_values
from apps.catalog.services.provision_steps import HTTP_METHODS, ROUTER_FIELDS, STACK_STEP_TYPES
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_packs import make_pack
from apps.catalog.tests.test_stacks import form_data, settings_post

URL = reverse("packs:steps-check")
CALL = {"type": "http", "method": "POST", "path": "/api/v1/x"}


class ByStepTests(SimpleTestCase):
    """Problem lines are sorted by the step they name."""

    def test_lines_by_step(self) -> None:
        """A step, a step of a loop, a field of a step; a line naming no step is general."""
        lines = [
            "steps[0]: http needs a path starting with /.",
            "steps[0].keep[1]: name is letters, digits and _, starting with a letter.",
            "steps[2].steps[0].body: ${secret:x}: the stack has no secret 'x'.",
            "The steps are a list.",
        ]
        self.assertEqual(
            steps_check.by_step(lines),
            {
                "steps": {
                    "steps[0]": [
                        "http needs a path starting with /.",
                        "keep[1]: name is letters, digits and _, starting with a letter.",
                    ],
                    "steps[2].steps[0]": ["body: ${secret:x}: the stack has no secret 'x'."],
                },
                "general": ["The steps are a list."],
            },
        )

    def test_parse(self) -> None:
        """An empty text is no step; a text that is not JSON says why."""
        self.assertEqual(steps_check.parse("  "), ([], ""))
        self.assertEqual(steps_check.parse("[1]"), ([1], ""))
        steps, error = steps_check.parse("[oops")
        self.assertIsNone(steps)
        self.assertIn("Expecting value", error)

    def test_commands_first(self) -> None:
        """An unclosed quote hides the other checks only when asked (the pack form)."""
        steps = [{"type": "exec", "container": "", "command": "echo 'open"}]
        _, both = steps_check.problems(steps)
        self.assertEqual(len(both), 3)
        _, first = steps_check.problems(steps, commands_first=True)
        self.assertEqual(len(first), 1)
        self.assertIn("a quote is not closed", first[0])


class StepsCheckViewTests(TestCase):
    """``POST /packs/steps-check``: the form as the editor posts it, the problems by step."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def check(self, data: dict, query: str = "") -> dict:
        """Post ``data`` and return the JSON answer."""
        response = self.client.post(URL + query, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_pack_steps(self) -> None:
        """A pack: no member or secret is checked, a bad path is named on its step."""
        steps = [
            {**CALL, "body": "${secret:any} ${node:any}"},
            {"type": "foreach", "each": "routers", "steps": [{**CALL, "path": "x"}]},
        ]
        answer = self.check({"steps": json.dumps(steps)})
        self.assertEqual(
            answer["steps"], {"steps[1].steps[0]": ["http needs a path starting with /."]}
        )
        self.assertEqual(answer["general"], [])
        empty = self.check({"steps": ""})
        self.assertEqual((empty["steps"], empty["general"]), ({}, []))

    def test_stack_context(self) -> None:
        """A stack: the members, secrets and settings typed in the form are the ones checked."""
        steps = [
            {
                **CALL,
                "body": "${node:app} ${node:ghost} ${secret:pw} ${secret:nope} ${setting:bgp_as}",
            }
        ]
        data = form_data(steps=json.dumps(steps), **settings_post(("bgp_as", "65000", "")))
        answer = self.check(data, "?for=stack")
        self.assertEqual(
            answer["steps"]["steps[0]"],
            [
                "body: ${node:ghost}: the stack has no member 'ghost'.",
                "body: ${secret:nope}: the stack has no secret 'nope'.",
            ],
        )
        answer = self.check({**data, "setting-0-name": ""}, "?for=stack")
        self.assertIn(
            "body: ${setting:bgp_as}: the stack declares no setting 'bgp_as'.",
            answer["steps"]["steps[0]"],
        )

    def test_command_text(self) -> None:
        """The text of a command is cut by the server: an unclosed quote is on its step."""
        steps = [{"type": "exec", "container": "c", "command": "echo 'open"}]
        answer = self.check({"steps": json.dumps(steps)})
        self.assertEqual(list(answer["steps"]), ["steps[0]"])
        self.assertIn("a quote is not closed", answer["steps"]["steps[0]"][0])

    def test_lines_and_accept(self) -> None:
        """The answer carries the collapsed line of each step as posted; a status typed wrong in
        ``accept`` is named on its step."""
        steps = [{**CALL, "name": "Make", "accept": [409, "abc", 700]}]
        answer = self.check({"steps": json.dumps(steps)})
        self.assertEqual(answer["lines"]["steps[0]"]["label"], "Make")
        self.assertEqual(answer["count_text"], "1 step")
        self.assertEqual(answer["kept_before"], {"steps[0]": []})
        self.assertEqual(answer["folds"], {"steps": []})
        self.assertIn(
            "accept: abc, 700 are not HTTP statuses (a number from 100 to 599).",
            answer["steps"]["steps[0]"],
        )

    def test_not_json(self) -> None:
        """Steps that are not JSON: one general problem."""
        answer = self.check({"steps": "[oops"})
        self.assertEqual(answer["steps"], {})
        self.assertTrue(answer["general"][0].startswith("The steps are not valid JSON"))

    def test_administrators_only(self) -> None:
        """A lab user gets a 403, like on the pack pages; GET is not allowed."""
        self.assertEqual(self.client.get(URL).status_code, 405)
        self.client.force_login(make_user("lab", Role.LAB_USER))
        self.assertEqual(self.client.post(URL, {"steps": "[]"}).status_code, 403)

    def test_pages_carry_the_url(self) -> None:
        """The stack and pack pages give the editor the address of the check."""
        stack_page = self.client.get(reverse("stacks:new"))
        self.assertContains(stack_page, f'data-steps-check-url="{URL}?for=stack"')
        pack_page = self.client.get(reverse("packs:new"))
        self.assertContains(pack_page, f'data-steps-check-url="{URL}"')


class StepsCatalogTests(SimpleTestCase):
    """The types, methods and values the editor offers come from the server."""

    def test_catalog(self) -> None:
        """Types with their words, those a loop may hold, the methods, the members."""
        data = steps_values.catalog(["app", "db"], ["pw"], ["bgp_as"])
        self.assertEqual([t["type"] for t in data["types"]], list(STACK_STEP_TYPES))
        self.assertEqual(data["types"][2], {"type": "http", "label": "API request"})
        self.assertNotIn("foreach", [t["type"] for t in data["inner_types"]])
        self.assertEqual(data["methods"], list(HTTP_METHODS))
        self.assertEqual(data["members"], ["app", "db"])

    def test_value_groups(self) -> None:
        """The values typed in the form; examples when there are none; the kept and loop
        groups the editor fills; the pack files, as JSON too for a .json."""
        groups = {g["name"]: g for g in steps_values.value_groups(["app"], ["pw"], [], [])}
        self.assertEqual(
            groups["Members"]["items"],
            [["${node:app}", "container"], ["${ip:app}", "mgmt address"]],
        )
        self.assertEqual(groups["Secrets"]["items"], [["${secret:pw}", "secret"]])
        self.assertEqual(groups["Settings"]["items"], [["${setting:}", "name of a setting"]])
        self.assertTrue(groups["Kept before this step"]["kept"])
        self.assertTrue(groups["Router of the loop"]["loop"])
        self.assertEqual(
            [v for v, _ in groups["Router of the loop"]["items"]],
            [f"${{router:{f}}}" for f in ROUTER_FIELDS],
        )
        self.assertNotIn("Files of the packs", groups)
        empty = {g["name"]: g for g in steps_values.value_groups([], [], ["as"], [("P", "a.json")])}
        self.assertEqual(empty["Members"]["items"][0], ["${node:app}", "container"])
        self.assertEqual(empty["Settings"]["items"], [["${setting:as}", "per instance"]])
        self.assertEqual(
            empty["Files of the packs"]["items"],
            [["${file:a.json}", "P"], ["${filejson:a.json}", "P"]],
        )


class StepsCatalogViewTests(TestCase):
    """The pages and the live check give the editor its data."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a pack with a file."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.pack = make_pack("Models")
        packs.put_file(cls.pack, "model.json", b"{}")

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def test_pages(self) -> None:
        """The stack and pack pages carry the catalog; the pack names its files."""
        stack_page = self.client.get(reverse("stacks:new"))
        self.assertContains(stack_page, 'id="steps-catalog"')
        self.assertContains(stack_page, 'data-steps-catalog="steps-catalog"')
        pack_page = self.client.get(reverse("packs:detail", args=[self.pack.pk]))
        self.assertContains(pack_page, "${filejson:model.json}")
        self.assertContains(pack_page, f'data-steps-check-url="{URL}?pack={self.pack.pk}"')
        # The editor opens with the collapsed line of each stored step, written by the server.
        self.assertIn("lines", stack_page.context["steps_catalog"])
        self.pack.steps = [{"type": "wait", "container": "app", "name": "Up"}]
        self.pack.save()
        page = self.client.get(reverse("packs:detail", args=[self.pack.pk]))
        self.assertEqual(page.context["steps_catalog"]["lines"]["steps[0]"]["label"], "Up")
        self.assertEqual(page.context["steps_catalog"]["count_text"], "1 step")
        self.assertIn("folds", stack_page.context["steps_catalog"])

    def test_check_sends_values(self) -> None:
        """The check answers the members and values of what is typed, even for bad JSON."""
        data = form_data(steps="[oops", secrets="pw, token")
        answer = self.client.post(URL + "?for=stack", data).json()
        self.assertEqual(answer["members"], ["app", "db"])
        secrets = next(g for g in answer["values"] if g["name"] == "Secrets")
        self.assertEqual([v for v, _ in secrets["items"]], ["${secret:pw}", "${secret:token}"])
        answer = self.client.post(f"{URL}?pack={self.pack.pk}", {"steps": "[]"}).json()
        self.assertIn("Files of the packs", [g["name"] for g in answer["values"]])


class EditorStateTests(SimpleTestCase):
    """What the editor draws from the steps, sent by the page and by the live check (was
    steps-editor.js: keptBefore, keptNames, count, foldRuns, pendingLine)."""

    STEPS = [
        {"type": "exec", "keep": [{"name": "token", "from": "stdout", "secret": True}]},
        {
            "type": "foreach",
            "steps": [{"type": "wait"}, {**CALL, "keep": [{"name": "cs", "from": "$.id"}]}, CALL],
        },
        {**CALL, "keep": [{"name": "token", "from": "$.t"}]},
        CALL,
    ]

    def test_kept_before(self) -> None:
        """Each step, by its place, offers the values kept by the steps before it."""
        before = steps_values.kept_before(self.STEPS)
        self.assertEqual(before["steps[0]"], [])
        token = ["${capture:token}", "step 1"]
        self.assertEqual(before["steps[1]"], [token])
        self.assertEqual(before["steps[1].steps[1]"], [token])
        self.assertEqual(before["steps[1].steps[2]"], [token, ["${capture:cs}", "step 2.2"]])
        self.assertEqual(
            before["steps[3]"],
            [token, ["${capture:cs}", "step 2.2"], ["${capture:token}", "step 3"]],
        )
        self.assertEqual(steps_values.kept_before("nope"), {})

    def test_kept_options(self) -> None:
        """The names "Skip if kept" offers, once each, with the first step that keeps it."""
        self.assertEqual(
            steps_values.kept_options(self.STEPS),
            [["token", "kept by step 1"], ["cs", "kept by step 2.2"]],
        )

    def test_state(self) -> None:
        """Lines, folds, the count, the kept values; nothing for a text that is not JSON."""
        state = steps_values.editor_state_of_text(json.dumps(self.STEPS))
        self.assertEqual(sorted(state), ["count_text", "folds", "kept", "kept_before", "lines"])
        self.assertEqual(state["count_text"], "7 steps")
        self.assertIn("steps[1].steps[2]", state["lines"])
        empty = steps_values.editor_state_of_text("[oops")
        self.assertEqual((empty["lines"], empty["count_text"]), ({}, "0 steps"))

    def test_pending_lines(self) -> None:
        """A step just added shows the verb of its type, from the server, until it answers."""
        pending = steps_values.catalog([], [], [])["pending"]
        self.assertEqual(sorted(pending), sorted(STACK_STEP_TYPES))
        self.assertEqual((pending["exec"]["verb"], pending["exec"]["verb_class"]), ("EXEC", "RUN"))
        self.assertEqual(pending["http"]["verb"], "GET")


class StepsValuesTests(TestCase):
    """The side panel "Values for the steps" of the stack page, rendered by the server."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def test_kept_names(self) -> None:
        """The values a sequence keeps carry the number of their step, in loops too (was
        keptNames for the panel in the editor)."""
        steps = [
            {"keep": [{"name": "token", "from": "stdout", "secret": True}]},
            {"type": "foreach", "steps": [{}, {"keep": [{"name": "cs", "from": "$.id"}]}]},
        ]
        self.assertEqual(
            steps_values.kept_names(steps),
            [
                {"name": "token", "at": "1", "secret": True},
                {"name": "cs", "at": "2.2", "secret": False},
            ],
        )
        self.assertEqual(steps_values.kept_names("nope"), [])

    def test_panel(self) -> None:
        """The posted members, secrets, settings and kept values; copied by a click."""
        steps = [{**CALL, "keep": [{"name": "token", "from": "$.t", "secret": True}]}]
        data = form_data(steps=json.dumps(steps), **settings_post(("bgp_as", "65000", "")))
        page = self.client.post(reverse("packs:steps-values"), data, HTTP_HX_REQUEST="true")
        self.assertContains(page, 'data-copy="${node:db}"')
        self.assertContains(page, 'data-copy="${secret:pw}"')
        self.assertContains(page, 'data-copy="${setting:bgp_as}"')
        self.assertContains(
            page,
            '<span class="ns-mono">${capture:token}</span>'
            '<small class="se-chip se-chip--secret">step 1</small>',
        )
        self.assertNotContains(page, "No step keeps a value yet.")
        empty = self.client.post(reverse("packs:steps-values"), form_data(steps="[oops"))
        self.assertContains(empty, "No step keeps a value yet.")

    def test_stack_page_asks_for_it(self) -> None:
        """The stack page loads the panel and posts the form again after each change."""
        page = self.client.get(reverse("stacks:new"))
        self.assertContains(page, f'hx-post="{reverse("packs:steps-values")}"')
        self.assertContains(page, 'hx-include="#stack-form"')
        self.assertContains(page, '<span class="cnt" id="stack-tab-steps">0</span>')

    def test_tab_count(self) -> None:
        """The count of the Provisioning tab comes with the panel, out of band (was
        stack-tabs.js): the steps of the stack, those of its loops not counted."""
        steps = [CALL, {"type": "foreach", "steps": [CALL]}]
        data = form_data(steps=json.dumps(steps))
        page = self.client.post(reverse("packs:steps-values"), data, HTTP_HX_REQUEST="true")
        self.assertContains(
            page, '<span class="cnt" id="stack-tab-steps" hx-swap-oob="true">2</span>'
        )
        empty = self.client.post(reverse("packs:steps-values"), form_data(steps="[oops"))
        self.assertContains(empty, 'id="stack-tab-steps" hx-swap-oob="true">0</span>')


class PackStepsFilesTests(TestCase):
    """The files of a pack that no step being edited sends, with a button to send each."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a pack with four files."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.pack = make_pack("Kit")
        for name in ("one.json", "three.json", "mibs/X.my", "four.tar.gz"):
            packs.put_file(cls.pack, name, b"x")
        cls.url = reverse("packs:steps-files", args=[cls.pack.pk])

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def test_unused_files(self) -> None:
        """A file sent, read by a body or by a command in a loop is used (was unusedFiles)."""
        steps = [
            {"type": "http", "path": "/a", "file": "one.json"},
            {"type": "http", "path": "/b", "body": '{"c": ${filejson:mibs/X.my}}'},
            {"type": "foreach", "steps": [{"type": "exec", "command": "cat ${file:two.txt}"}]},
        ]
        page = self.client.post(self.url, {"steps": json.dumps(steps)}, HTTP_HX_REQUEST="true")
        self.assertContains(page, "Files of Kit that no step sends")
        self.assertContains(
            page, 'data-steps-import="three.json" data-content-type="application/json"'
        )
        self.assertContains(
            page, 'data-steps-import="four.tar.gz" data-content-type="application/gzip"'
        )
        self.assertNotContains(page, 'data-steps-import="one.json"')
        self.assertNotContains(page, 'data-steps-import="mibs/X.my"')

    def test_all_used_or_not_json(self) -> None:
        """Nothing to show when every file is sent, or when the steps are not JSON."""
        steps = [
            {"type": "http", "path": "/", "file": name}
            for name in ("one.json", "three.json", "mibs/X.my", "four.tar.gz")
        ]
        self.assertNotContains(self.client.post(self.url, {"steps": json.dumps(steps)}), "<table")
        self.assertNotContains(self.client.post(self.url, {"steps": "[oops"}), "<table")

    def test_pack_page_asks_for_it(self) -> None:
        """The pack page loads the table with its steps, again after each change; a new pack
        has no file and no table; another user gets a 403."""
        page = self.client.get(reverse("packs:detail", args=[self.pack.pk]))
        self.assertContains(page, f'hx-post="{self.url}" hx-include="#id_steps"')
        self.assertNotContains(self.client.get(reverse("packs:new")), 'id="steps-files"')
        self.client.force_login(make_user("lab", Role.LAB_USER))
        self.assertEqual(self.client.post(self.url, {"steps": "[]"}).status_code, 403)
