"""Tests of ``validate_steps``: the Python mirror of the daemon checks (provisioning 2.3)."""

from django.test import SimpleTestCase

from apps.catalog.services.provision_steps import StepsContext, runnable, validate_steps

WAIT = {"type": "wait", "container": "${node:app}", "timeout": 60}
EXEC = {"type": "exec", "container": "c", "cmd": ["prelude-x", "user", "token"]}
HTTP = {"type": "http", "method": "POST", "path": "/api/v1/x", "body": "{}", "accept": [409]}


class ValidateStepsTests(SimpleTestCase):
    """Shape, per-type rules, keep, variables."""

    def test_valid_sequence(self) -> None:
        """A sequence with the four types, keeps and a loop is accepted."""
        steps = [
            WAIT,
            {**EXEC, "skip_if_kept": "token", "keep": [{"name": "token", "from": "stdout"}]},
            {**HTTP, "keep": [{"name": "cs_id", "from": "$.id"}]},
            {
                "type": "foreach",
                "each": "routers",
                "steps": [{**HTTP, "body": '{"h": "${router:name}", "t": "${capture:cs_id}"}'}],
            },
        ]
        self.assertEqual(validate_steps(steps), [])
        self.assertEqual(validate_steps([]), [])

    def test_not_a_list_or_object(self) -> None:
        """The steps are a list of objects."""
        self.assertTrue(validate_steps({"type": "wait"}))
        self.assertIn("steps[0]", validate_steps(["x"])[0])

    def test_unknown_type_and_setting(self) -> None:
        """An unknown type, or a setting the type does not have, names the step."""
        self.assertIn("unknown type", validate_steps([{"type": "sleep"}])[0])
        self.assertIn("unknown type", validate_steps([{}])[0])
        self.assertIn("'cmd'", validate_steps([{**WAIT, "cmd": ["x"]}])[0])

    def test_per_type_rules(self) -> None:
        """The rules of the daemon: container, command, path, loop."""
        cases = [
            ({"type": "wait"}, "needs a container"),
            ({"type": "wait", "container": "c", "timeout": 0}, "timeout"),
            ({"type": "exec", "container": "c"}, "needs a command"),
            ({"type": "exec", "container": "c", "cmd": []}, "needs a command"),
            ({"type": "exec", "container": "c", "cmd": ["a"], "allow_failure": "yes"}, "allow"),
            ({"type": "http", "path": "api"}, "path starting with /"),
            ({**HTTP, "method": "FETCH"}, "method"),
            ({**HTTP, "accept": ["409"]}, "accept"),
            ({**HTTP, "accept": [99]}, "accept"),
            ({**HTTP, "file": "a", "body": "b"}, "not both"),
            ({**HTTP, "basic": {"user": "u"}}, "basic"),
            ({"type": "foreach", "each": "nodes", "steps": [WAIT]}, "each: routers"),
            ({"type": "foreach", "each": "routers", "steps": []}, "needs steps"),
        ]
        for step, text in cases:
            with self.subTest(step=step):
                errors = validate_steps([step])
                self.assertTrue(errors and text in " ".join(errors), errors)

    def test_no_nested_loop(self) -> None:
        """A foreach inside a foreach is refused, the error names the inner step."""
        inner = {"type": "foreach", "each": "routers", "steps": [WAIT]}
        errors = validate_steps([{"type": "foreach", "each": "routers", "steps": [inner]}])
        self.assertEqual(len(errors), 1)
        self.assertIn("steps[0].steps[0]", errors[0])
        self.assertIn("loop inside a loop", errors[0])

    def test_keep_rules(self) -> None:
        """Keep names, sources, and stdout only for exec."""
        bad = [
            {"name": "1x", "from": "stdout"},
            {"name": "x", "from": "body"},
            {"name": "x"},
            {"name": "x", "from": "stdout", "extra": 1},
        ]
        for keep in bad:
            with self.subTest(keep=keep):
                self.assertTrue(validate_steps([{**EXEC, "keep": [keep]}]))
        self.assertTrue(validate_steps([{**HTTP, "keep": [{"name": "x", "from": "stdout"}]}]))
        self.assertTrue(validate_steps([{**EXEC, "keep": "x"}]))

    def test_variables(self) -> None:
        """Unknown kinds are refused; router only in a loop; members, secrets, files checked."""
        context = StepsContext(members={"app"}, secrets={"pw"}, files={"a.json"})
        ok = {
            **HTTP,
            "body": "${node:app} ${ip:app} ${account:password} ${secret:pw} ${instance} ${lab}"
            " ${filejson:a.json}",
        }
        self.assertEqual(validate_steps([ok], context), [])
        for text, part in [
            ("${what}", "unknown variable"),
            ("${node:db}", "no member 'db'"),
            ("${ip:db}", "no member 'db'"),
            ("${account:token}", "unknown variable"),
            ("${secret:x}", "no secret 'x'"),
            ("${file:b}", "no file 'b'"),
            ("${router:name}", "only inside a foreach"),
        ]:
            with self.subTest(text=text):
                errors = validate_steps([{**HTTP, "body": text}], context)
                self.assertTrue(errors and part in errors[0], errors)
        loop = {"type": "foreach", "each": "routers", "steps": [{**HTTP, "body": "${router:x}"}]}
        self.assertIn("a router has", validate_steps([loop])[0])

    def test_without_context_members_not_checked(self) -> None:
        """A pack alone cannot know members: nothing is refused for them."""
        self.assertEqual(validate_steps([{**HTTP, "body": "${node:db} ${file:z}"}]), [])

    def test_http_file_must_exist(self) -> None:
        """An http step sends a file the packs have."""
        step = {"type": "http", "path": "/x", "file": "m.tar.gz", "field": "f"}
        self.assertEqual(validate_steps([step], StepsContext(files={"m.tar.gz"})), [])
        self.assertIn("packs do not have", validate_steps([step], StepsContext(files=set()))[0])

    def test_group_on_every_type(self) -> None:
        """``group`` is accepted on each type, at the top and inside a loop."""
        loop = {"type": "foreach", "each": "routers", "group": "Devices", "steps": [
            {**HTTP, "group": "Device"}]}  # fmt: skip
        steps = [{**WAIT, "group": "Start"}, {**EXEC, "group": "Start"}, {**HTTP, "group": "x"}]
        self.assertEqual(validate_steps([*steps, loop]), [])
        cli = {**CLI, "group": "Token"}
        self.assertEqual(validate_steps([cli], TEMPLATE), [])

    def test_group_rules(self) -> None:
        """A name of 1 to 60 characters on one line; a wrong one names the step."""
        self.assertEqual(validate_steps([{**WAIT, "group": " " + "g" * 60 + " "}]), [])
        for value in ("", "   ", "g" * 61, "two\nlines", "a\rb", 3, None, ["x"]):
            with self.subTest(value=value):
                errors = validate_steps([WAIT, {**HTTP, "group": value}])
                self.assertEqual(
                    errors, ["steps[1]: group is a name of 1 to 60 characters on one line."]
                )
        inner = validate_steps([{"type": "foreach", "each": "routers", "steps": [
            {**HTTP, "group": ""}]}])  # fmt: skip
        self.assertIn("steps[0].steps[0]: group", inner[0])

    def test_runnable_drops_display_keys(self) -> None:
        """``runnable``: the steps without ``group`` and ``example``, loops included, the
        steps given unchanged."""
        steps = [
            {**WAIT, "group": "Start"},
            {**HTTP, "group": "x", "example": "{}"},
            {"type": "foreach", "each": "routers", "group": "Devices",
             "steps": [{**HTTP, "group": "Device", "example": "{}"}]},
        ]  # fmt: skip
        self.assertEqual(
            runnable(steps),
            [WAIT, HTTP, {"type": "foreach", "each": "routers", "steps": [HTTP]}],
        )
        self.assertEqual(steps[0]["group"], "Start")
        self.assertEqual(steps[2]["steps"][0]["group"], "Device")
        self.assertIsNone(runnable(None))


CLI = {
    "type": "cli",
    "commands": ["execute api-user generate-key maestro-api"],
    "answers": [
        {"prompt": "Please enter current administrator password:", "send": "${node:password}"}
    ],
    "keep": [{"from": "regex:New API key: (\\S+)", "name": "token", "secret": True}],
}
TEMPLATE = StepsContext(section="template")


class FirewallStepsTests(SimpleTestCase):
    """Template sections: cli, retry, skip_if_empty, regex and xpath keeps, ${node:<field>},
    and foreach firewalls in stack sections (contract)."""

    def test_target_template_section(self) -> None:
        """The FortiGate and PAN-OS sections of the target pack are accepted."""
        steps = [
            CLI,
            {
                **HTTP,
                "path": "/api/v2/monitor/system/vmlicense/upload",
                "skip_if_empty": "${node:license}",
                "auth": "Bearer ${capture:token}",
                "body": '{"file_content": ${nodejson:license_b64}}',
                "accept": [200],
            },
            {**HTTP, "method": "GET", "path": "/status", "retry": {"every": 20, "timeout": 900}},
            {
                **HTTP,
                "path": "/api/?type=keygen&user=${node:username}&password=${node:password}",
                "keep": [{"from": "xpath:/response/result/key", "name": "token", "secret": True}],
            },
        ]
        self.assertEqual(validate_steps(steps, TEMPLATE), [])

    def test_cli_only_in_a_template_section(self) -> None:
        """A cli step needs a node to sign in to."""
        self.assertIn("only in a template section", validate_steps([CLI])[0])

    def test_cli_rules(self) -> None:
        """Commands, answers, timeout; regex keeps only from cli, exec or http."""
        cases = [
            ({**CLI, "commands": []}, "cli needs commands"),
            ({**CLI, "commands": "show"}, "cli needs commands"),
            ({**CLI, "answers": [{"prompt": "x"}]}, "answers"),
            ({**CLI, "answers": "x"}, "answers"),
            ({**CLI, "timeout": 0}, "timeout"),
            ({**CLI, "keep": [{"from": "stdout", "name": "x"}]}, "only for exec"),
            ({**CLI, "keep": [{"from": "regex:(", "name": "x"}]}, "not a regular expression"),
            ({**CLI, "keep": [{"from": "$.id", "name": "x"}]}, "JSON paths are for http"),
        ]
        for step, text in cases:
            with self.subTest(step=step):
                errors = validate_steps([step], TEMPLATE)
                self.assertTrue(errors and text in " ".join(errors), errors)

    def test_retry_bounds(self) -> None:
        """every from 1 to 300 s, timeout from every to 3600 s, on http only."""
        for retry in ({"every": 0, "timeout": 10}, {"every": 301, "timeout": 900},
                      {"every": 20, "timeout": 3601}, {"every": 20, "timeout": 10},
                      {"every": 20}, "20"):  # fmt: skip
            with self.subTest(retry=retry):
                errors = validate_steps([{**HTTP, "retry": retry}])
                self.assertTrue(errors and "retry" in errors[0], errors)
        self.assertIn("'retry'", validate_steps([{**EXEC, "retry": {"every": 1, "timeout": 2}}])[0])

    def test_xpath_and_skip_if_empty(self) -> None:
        """xpath: an absolute path of element names, on http; skip_if_empty is a text."""
        bad = validate_steps([{**HTTP, "keep": [{"from": "xpath:response/key", "name": "k"}]}])
        self.assertIn("xpath", bad[0])
        self.assertIn(
            "xpath", validate_steps([{**EXEC, "keep": [{"from": "xpath:/a", "name": "k"}]}])[0]
        )
        self.assertIn("skip_if_empty", validate_steps([{**HTTP, "skip_if_empty": 3}])[0])

    def test_node_fields(self) -> None:
        """In a template section ${node:..} is a field of the node; in a stack, a member."""
        self.assertIn("a node has", validate_steps([{**HTTP, "body": "${node:app}"}], TEMPLATE)[0])
        self.assertIn(
            "only in a template section",
            validate_steps([{**HTTP, "body": "${nodejson:license_b64}"}])[0],
        )
        for text in ("${secret:pw}", "${account:user}", "${ip:app}", "${router:name}"):
            with self.subTest(text=text):
                errors = validate_steps([{**HTTP, "body": text}], TEMPLATE)
                self.assertTrue(errors, text)

    def test_foreach_firewalls(self) -> None:
        """${firewall:..} only in a loop over the firewalls, ${router:..} only over routers."""
        loop = {
            "type": "foreach",
            "each": "firewalls",
            "steps": [{**HTTP, "body": '{"t": "${firewall:token}", "s": "${firewall:scope}"}'}],
        }
        self.assertEqual(validate_steps([loop]), [])
        wrong = {**loop, "steps": [{**HTTP, "body": "${router:name}"}]}
        self.assertIn("over the routers", validate_steps([wrong])[0])
        field = {**loop, "steps": [{**HTTP, "body": "${firewall:serial}"}]}
        self.assertIn("a firewall has", validate_steps([field])[0])
        self.assertIn(
            "over the firewalls", validate_steps([{**HTTP, "body": "${firewall:name}"}])[0]
        )
        self.assertIn(
            "only in a stack section",
            validate_steps([{"type": "foreach", "each": "firewalls", "steps": [HTTP]}], TEMPLATE)[
                0
            ],
        )
