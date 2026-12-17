"""The steps of a pack read only (a Git pack, a folder preview): rendered by the server."""

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from apps.catalog.services import steps_readonly

STEPS = [
    {"type": "wait", "container": "${node:app}", "timeout": 60},
    {
        "type": "exec",
        "name": "Token",
        "container": "${node:app}",
        "cmd": ["tool", "token", "-p", "a b"],
        "keep": [{"name": "token", "from": "stdout", "secret": True}],
        "allow_failure": True,
    },
    {
        "type": "foreach",
        "each": "routers",
        "steps": [
            {
                "type": "http",
                "method": "patch",
                "path": "/api/x",
                "file": "m.json",
                "auth": "none",
                "accept": [409],
            }
        ],
    },
]


class StepsReadOnlyTests(SimpleTestCase):
    """One line per step, as the editor writes it, and what the step does under it."""

    def test_rows(self) -> None:
        """Verb, label and detail; the command as text; the steps of a loop numbered 3.1."""
        rows = steps_readonly.rows(STEPS)
        self.assertEqual(
            [r["line"] for r in rows],
            [
                {
                    "verb": "WAIT",
                    "verb_class": "WAIT",
                    "label": "${node:app} · up to 60 s",
                    "detail": "",
                    "mono": True,
                },
                {
                    "verb": "EXEC",
                    "verb_class": "RUN",
                    "label": "Token",
                    "detail": "app $ tool token -p 'a b'",
                    "mono": False,
                },
                {
                    "verb": "FOR EACH",
                    "verb_class": "LOOP",
                    "label": "For each router",
                    "detail": "for each router of the lab · 1 step",
                    "mono": False,
                },
            ],
        )
        self.assertEqual(
            rows[1]["chips"],
            [
                {"text": "token ← output", "kind": "secret"},
                {"text": "failure allowed", "kind": "opt"},
            ],
        )
        inner = rows[2]["children"][0]
        self.assertEqual(inner["number"], "3.1")
        # PATCH has the colour of PUT through the stylesheet (se-verb--PATCH).
        self.assertEqual((inner["line"]["verb"], inner["line"]["verb_class"]), ("PATCH", "PATCH"))
        fields = {f["label"]: f["value"] for f in inner["fields"]}
        self.assertEqual(fields["Authentication"], "none on this call")
        self.assertEqual(fields["Accepted besides 2xx"], "409")
        self.assertEqual(steps_readonly.count(STEPS), 4)
        self.assertEqual(steps_readonly.rows("nope"), [])

    def test_template(self) -> None:
        """A <details> per step, the loop inside its step, no input."""
        html = render_to_string(
            "pack/partials/steps_readonly.html",
            {"steps_rows": steps_readonly.rows(STEPS), "steps_count": 4},
        )
        self.assertIn("4 steps · click a line to open it", html)
        self.assertEqual(html.count("<details"), 4)
        self.assertIn('<pre class="se-code se-ro-text">tool token -p &#x27;a b&#x27;</pre>', html)
        self.assertNotIn("<input", html)


class StepLinesTests(SimpleTestCase):
    """The collapsed line of each step, written by the server for the editor and the read-only
    pages: one place for it."""

    def line(self, step: dict) -> dict:
        return steps_readonly.step_lines([step])["steps[0]"]

    def test_request(self) -> None:
        """The method is the verb and its colour; the label leads, the path is the detail; kept
        values, accepted statuses and the values read from earlier steps are chips."""
        post = self.line(
            {
                "type": "http",
                "method": "post",
                "path": "/api/v1/credential-sets",
                "name": "cs",
                "keep": [{"name": "cs_id", "from": "$.id"}],
                "accept": [422],
                "body": '{"router": "${capture:rid}"}',
            }
        )
        self.assertEqual(
            {k: post[k] for k in ("verb", "verb_class", "label", "detail", "mono")},
            {
                "verb": "POST",
                "verb_class": "POST",
                "label": "cs",
                "detail": "/api/v1/credential-sets",
                "mono": False,
            },
        )
        self.assertEqual(
            [(c["text"], c["kind"]) for c in post["chips"]],
            [("cs_id", "keep"), ("accepts 422", "opt"), ("uses rid", "use")],
        )
        bare = self.line({"type": "http", "method": "PATCH", "path": "/x"})
        self.assertEqual((bare["verb_class"], bare["label"], bare["mono"]), ("PATCH", "/x", True))

    def test_command(self) -> None:
        """The first line with text, cut at 80; the short container as a prompt; the options."""
        step = {
            "type": "exec",
            "container": "${node:app}",
            "command": "\n\nprelude-collector user token \\\n -u netstudio\n\n",
            "allow_failure": True,
            "skip_if_kept": "token",
            "keep": [{"name": "token", "from": "stdout", "secret": True}],
        }
        line = self.line(step)
        self.assertEqual((line["verb"], line["verb_class"]), ("EXEC", "RUN"))
        self.assertEqual(line["label"], "app $ prelude-collector user token")
        self.assertEqual(
            [(c["text"], c["kind"]) for c in line["chips"]],
            [
                ("token ← output", "secret"),
                ("failure allowed", "opt"),
                ("skip if token kept", "opt"),
            ],
        )
        long = self.line({"type": "exec", "command": "x" * 200})
        self.assertTrue(len(long["label"]) <= 80 and long["label"].endswith("…"))

    def test_wait_and_loop(self) -> None:
        """A wait names its container and timeout; a loop counts its steps, which have their own
        lines at their place."""
        wait = self.line({"type": "wait", "container": "c", "timeout": 30, "name": "Up"})
        self.assertEqual((wait["label"], wait["detail"]), ("Up", "c · up to 30 s"))
        lines = steps_readonly.step_lines([{"type": "foreach", "steps": [{"type": "wait"}]}])
        self.assertEqual(sorted(lines), ["steps[0]", "steps[0].steps[0]"])
        self.assertEqual(
            (lines["steps[0]"]["label"], lines["steps[0]"]["detail"]),
            ("For each router", "for each router of the lab · 1 step"),
        )


class EditorLineTests(SimpleTestCase):
    """What the steps editor draws besides the line, written by the server (was steps-editor.js:
    shortContainer, the tab counts, foldRuns and commonWord)."""

    def line(self, step: dict) -> dict:
        return steps_readonly.step_lines([step])["steps[0]"]

    def test_prompt_of_a_command(self) -> None:
        """The terminal of a command reads the short container."""
        self.assertEqual(self.line({"type": "exec", "container": "${node:app}"})["prompt"], "app $")
        self.assertEqual(self.line({"type": "exec", "container": "raw"})["prompt"], "raw $")
        self.assertEqual(self.line({"type": "exec"})["prompt"], " $")
        self.assertEqual(self.line({"type": "wait"})["prompt"], "")

    def test_tabs_of_a_request(self) -> None:
        """The words on the tabs of a request: body, authentication, statuses, kept, options."""
        bare = self.line({"type": "http", "path": "/x"})
        self.assertEqual(
            bare["tabs"],
            {"body": "none", "auth": "sequence", "accept": "2xx", "keep": "0", "options": ""},
        )
        full = self.line(
            {
                "type": "http",
                "path": "/x",
                "file": "m.json",
                "basic": {"user": "u", "password": "p"},
                "accept": [409, 422],
                "keep": [{"name": "a", "from": "$.a"}, {"name": "b", "from": "$.b"}],
                "skip_if_kept": "a",
            }
        )
        self.assertEqual(
            full["tabs"],
            {
                "body": "file",
                "auth": "basic",
                "accept": "2xx, 409, 422",
                "keep": "2",
                "options": "set",
            },
        )
        words = [
            self.line({"type": "http", "body": "{}", "auth": a})["tabs"]["auth"]
            for a in ("none", "Bearer x")
        ]
        self.assertEqual(words, ["none", "custom"])
        self.assertEqual(self.line({"type": "http", "body": "{}"})["tabs"]["body"], "text")
        self.assertEqual(self.line({"type": "wait"})["tabs"], {})

    def test_folds(self) -> None:
        """Three requests or more in a row to the same method and path fold into one line, in
        loops too; the word their labels share names them."""

        def post(name: str) -> dict:
            return {"type": "http", "method": "POST", "path": "/m", "name": name}

        steps = [
            {"type": "wait"},
            post("Model a"),
            post("Model b"),
            post("Model c"),
            {"type": "http", "method": "GET", "path": "/m"},
            post("x"),
            post("y"),
            {
                "type": "foreach",
                "steps": [post("A b"), post("C d"), {**post(""), "file": "f.json"}],
            },
        ]
        folds = steps_readonly.folds(steps)
        self.assertEqual(sorted(folds), ["steps", "steps[7].steps"])
        self.assertEqual(
            folds["steps"],
            [
                {
                    "start": 1,
                    "end": 3,
                    "verb": "POST",
                    "verb_class": "POST",
                    "title": "3 × Model",
                    "detail": "/m · a, b, c",
                    "chip": "show 3",
                    "origin": "request",
                }
            ],
        )
        inner = folds["steps[7].steps"][0]
        self.assertEqual(
            (inner["title"], inner["detail"]), ("3 × request", "/m · A b, C d, f.json")
        )
        self.assertEqual(steps_readonly.folds("nope"), {"steps": []})

    def test_folds_follow_the_group_first(self) -> None:
        """The rule of the pack pages (pack_groups.entries): two top-level steps or more in a row
        with the same ``group`` fold first, whatever their types, titled by it; a grouped step
        never joins a run of requests; a loop breaks a run and is never folded in; the
        ``group`` of the steps in a loop is not read."""

        def post(name: str, group: str = "") -> dict:
            step = {"type": "http", "method": "POST", "path": "/m", "name": name}
            return {**step, "group": group} if group else step

        steps = [
            {"type": "wait", "name": "Healthy", "group": "Start"},
            {"type": "exec", "name": "Account", "group": " Start "},
            post("Model a", "Models"),
            post("Model b", "Models"),
            post("Model c"),
            post("Model d"),
            post("Model e"),
            {"type": "wait", "name": "Alone", "group": "Solo"},
            {"type": "foreach", "group": "Start", "steps": [post("x", "G"), post("y", "G")]},
            {"type": "wait", "group": "Start"},
        ]
        folds = steps_readonly.folds(steps)
        lines = [(f["start"], f["end"], f["title"], f["origin"]) for f in folds["steps"]]
        self.assertEqual(
            lines,
            [(0, 1, "Start", "pack"), (2, 3, "Models", "pack"), (4, 6, "3 × Model", "request")],
        )
        start = folds["steps"][0]
        self.assertEqual(
            (start["verb"], start["detail"], start["chip"]), ("WAIT", "Healthy, Account", "show 2")
        )
        # Two requests in a loop: below FOLD_SIZE, their group not read.
        self.assertEqual(folds["steps[8].steps"], [])
        # Two grouped requests then one plain one: the group folds, the plain one stays alone.
        mixed = [post("a", "G"), post("b", "G"), post("c")]
        self.assertEqual([f["origin"] for f in steps_readonly.folds(mixed)["steps"]], ["pack"])

    def test_count_text(self) -> None:
        """The steps, those of the loops included."""
        self.assertEqual(steps_readonly.count_text([{"type": "wait"}]), "1 step")
        loop = [{"type": "wait"}, {"type": "foreach", "steps": [{"type": "wait"}]}]
        self.assertEqual(steps_readonly.count_text(loop), "3 steps")
        self.assertEqual(steps_readonly.count_text(None), "0 steps")
