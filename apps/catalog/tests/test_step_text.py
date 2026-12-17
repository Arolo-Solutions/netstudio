"""The text of a command in the steps editor: cut into arguments on the server, never run by a
shell (steps editor)."""

import json

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Pack, Stack
from apps.catalog.services.step_text import (
    DOTS,
    content_type_for,
    for_editor,
    join_command,
    normalize_steps,
    preview_args,
    split_command,
)
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_packs import make_pack
from apps.catalog.tests.test_stacks import form_data, make_stack


class ContentTypeTests(SimpleTestCase):
    """The content type a request sends a pack file with (was contentTypeFor in the editor)."""

    def test_by_name(self) -> None:
        """The usual files of a tool, upper case too; the rest from mimetypes or octet-stream."""
        cases = {
            "demo_vpn-vrfs.json": "application/json",
            "X.JSON": "application/json",
            "l3vpn.tar.gz": "application/gzip",
            "a.tgz": "application/gzip",
            "CISCO-SMI.my": "text/plain",
            "values.yaml": "text/plain",
            "m.zip": "application/zip",
            "a.bin": "application/octet-stream",
            "a.pdf": "application/pdf",
            "a.tar.bz2": "application/octet-stream",
            "noext": "application/octet-stream",
            "": "application/octet-stream",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(content_type_for(name), expected)


class SplitTests(SimpleTestCase):
    """shlex, without any shell."""

    def test_lines_and_continuations(self) -> None:
        """A backslash at the end of a line goes on; a plain newline separates too."""
        text = (
            "prelude-collector user create \\\n    -u netstudio -e a@b.c \\\n"
            "    -p '${secret:pw}' --keep-password"
        )
        self.assertEqual(
            split_command(text),
            [
                "prelude-collector",
                "user",
                "create",
                "-u",
                "netstudio",
                "-e",
                "a@b.c",
                "-p",
                "${secret:pw}",
                "--keep-password",
            ],
        )
        self.assertEqual(split_command("echo a\necho b"), ["echo", "a", "echo", "b"])
        self.assertEqual(
            split_command("a \\  \n b"), ["a", "b"], "spaces after the backslash are fine"
        )

    def test_quotes_keep_spaces_and_nothing_is_a_shell(self) -> None:
        """Quoted arguments keep their spaces; $, ;, |, > and ` are plain characters."""
        self.assertEqual(
            split_command('sh -c "echo a b; ls | wc"'), ["sh", "-c", "echo a b; ls | wc"]
        )
        self.assertEqual(
            split_command("echo $HOME ; rm -rf / > x `id`"),
            ["echo", "$HOME", ";", "rm", "-rf", "/", ">", "x", "`id`"],
        )
        self.assertEqual(split_command("echo '' x"), ["echo", "", "x"])
        self.assertEqual(split_command("# not a comment"), ["#", "not", "a", "comment"])

    def test_unclosed_quote_is_an_error(self) -> None:
        """A quote left open is refused, not guessed."""
        with self.assertRaisesMessage(ValueError, "a quote is not closed"):
            split_command("echo 'oops")

    def test_join_is_the_inverse(self) -> None:
        """What is joined splits back to the same arguments, whatever the characters."""
        for args in [
            [
                "a",
                "b c",
                "",
                "it's",
                'say "hi"',
                "back\\slash",
                "${secret:x}",
                "-p=${a}:${b}",
                "a;b",
                "$(id)",
                "x\ny",
            ],
            ["prelude-collector", "user", "token", "-u", "${account:user}", "-d", "netstudio"],
        ]:
            self.assertEqual(split_command(join_command(args)), args, args)

    def test_join_keeps_variables_plain(self) -> None:
        """No quotes around ${...}: the text reads like what was written."""
        self.assertEqual(join_command(["-p", "${secret:pw}", "a b"]), "-p ${secret:pw} 'a b'")


class PreviewTests(SimpleTestCase):
    """The arguments the terminal of a command step shows under the text (was splitCommand and
    secretDots in the editor)."""

    def test_arguments(self) -> None:
        """Cut like the save cuts; secrets as dots, values as variables, an empty one as ''."""
        self.assertEqual(
            preview_args("tool -p ${secret:pw} -u ${account:user} '' \\\n  --keep"),
            [
                {"text": "tool", "kind": ""},
                {"text": "-p", "kind": ""},
                {"text": DOTS, "kind": "secret"},
                {"text": "-u", "kind": ""},
                {"text": "${account:user}", "kind": "var"},
                {"text": "''", "kind": ""},
                {"text": "--keep", "kind": ""},
            ],
        )
        hidden = preview_args("x ${account:password} ${generated:k} ${peer:a:b} -p=${secret:a}")
        self.assertEqual([a["text"] for a in hidden], ["x", DOTS, DOTS, DOTS, f"-p={DOTS}"])
        self.assertEqual(
            [a["text"] for a in preview_args('echo "x \\"y\\"" z\\ w')], ["echo", 'x "y"', "z w"]
        )
        self.assertEqual(preview_args(""), [])
        with self.assertRaises(ValueError):
            preview_args("echo 'open")


class StepArgsViewTests(TestCase):
    """``POST /packs/step-args``: the foot of the terminal, rendered by the server."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def post(self, command: str):
        """Post ``command`` as the editor does (htmx)."""
        return self.client.post(
            reverse("packs:step-args"), {"command": command}, HTTP_HX_REQUEST="true"
        )

    def test_arguments(self) -> None:
        """The count and each argument; a secret as dots."""
        page = self.post("tool -p ${secret:pw}")
        self.assertContains(page, "The container gets 3 arguments, no shell:")
        self.assertContains(page, f'<span class="se-arg se-arg--secret">{DOTS}</span>')
        self.assertNotContains(page, "secret:pw")
        self.assertContains(self.post("ls"), "The container gets 1 argument, no shell:")
        self.assertNotContains(self.post(""), "The container gets")

    def test_unclosed_quote(self) -> None:
        """A text the server cannot cut says so."""
        self.assertContains(self.post("echo 'open"), "A quote is not closed")

    def test_administrators_only(self) -> None:
        """A lab user gets a 403; the pages give the editor the address."""
        page = self.client.get(reverse("stacks:new"))
        self.assertContains(page, f'data-steps-args-url="{reverse("packs:step-args")}"')
        self.client.force_login(make_user("lab", Role.LAB_USER))
        self.assertEqual(self.post("ls").status_code, 403)


class NormalizeTests(SimpleTestCase):
    """The steps the editor sends and the steps it is given."""

    STEPS = [
        {"type": "exec", "container": "c", "cmd": ["tool", "user", "create", "-p", "a b"]},
        {
            "type": "foreach",
            "each": "routers",
            "steps": [{"type": "exec", "container": "c", "cmd": ["echo", "${router:name}"]}],
        },
        {"type": "http", "path": "/x"},
    ]

    def test_for_editor_adds_the_text_and_keeps_the_rest(self) -> None:
        """Each exec step gets ``command``, a loop's too; others are as they were."""
        shown = for_editor(self.STEPS)
        self.assertEqual(shown[0]["command"], "tool user create -p 'a b'")
        self.assertEqual(shown[1]["steps"][0]["command"], "echo ${router:name}")
        self.assertEqual(shown[2], {"type": "http", "path": "/x"})
        self.assertNotIn("command", self.STEPS[0], "the stored steps are not changed")

    def test_round_trip_is_the_identity(self) -> None:
        """Shown then normalized: the stored form again, with no ``command`` left."""
        back, errors = normalize_steps(for_editor(self.STEPS))
        self.assertEqual((back, errors), (self.STEPS, []))

    def test_editing_the_text_changes_cmd(self) -> None:
        """The editor sends ``command``: it replaces ``cmd``."""
        shown = for_editor(self.STEPS)
        shown[0]["command"] = "tool user create \\\n -p 'new pw'"
        back, errors = normalize_steps(shown)
        self.assertEqual((back[0]["cmd"], errors), (["tool", "user", "create", "-p", "new pw"], []))

    def test_problems_name_the_step(self) -> None:
        """An unclosed quote, an empty command, a command on another type."""
        steps = [
            {"type": "exec", "container": "c", "command": "echo 'oops"},
            {"type": "exec", "container": "c", "command": "  \n "},
            {"type": "wait", "container": "c", "command": "x"},
            {
                "type": "foreach",
                "each": "routers",
                "steps": [{"type": "exec", "container": "c", "command": "a 'b"}],
            },
        ]
        _, errors = normalize_steps(steps)
        self.assertIn("steps[0]", errors[0])
        self.assertIn("quote is not closed", errors[0])
        self.assertIn("steps[1]", errors[1])
        self.assertIn("steps[2]: only a command step", errors[2])
        self.assertIn("steps[3].steps[0]", errors[3])

    def test_not_a_list_passes_through(self) -> None:
        """Shapes the checks refuse later are left alone here."""
        self.assertEqual(normalize_steps({"a": 1}), ({"a": 1}, []))
        self.assertEqual(for_editor("x"), "x")


class FormsTests(TestCase):
    """The stack and pack forms read and write the command text."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a stack."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.stack = make_stack()
        cls.url = reverse("stacks:detail", args=[cls.stack.pk])

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def test_the_shipped_sequences_show_as_they_are(self) -> None:
        """Every exec step of the shipped stacks has a text, and the round trip changes nothing
        (no data migration: the JSON stays the source)."""
        for stack in Stack.objects.filter(slug__startswith="prelude-"):
            with self.subTest(slug=stack.slug):
                shown = for_editor(stack.steps)
                back, errors = normalize_steps(shown)
                self.assertEqual((back, errors), (stack.steps, []))

    def test_stack_form_saves_the_text_as_a_list(self) -> None:
        """``command`` becomes ``cmd`` in the stored steps; the page shows the text back."""
        step = {
            "type": "exec",
            "container": "${node:app}",
            "command": "tool user create \\\n -p 'a b' -u x",
        }
        data = form_data(
            name=self.stack.name, instance_name="demo", steps=json.dumps([step]), api_url="http://x"
        )
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        stored = Stack.objects.get(pk=self.stack.pk).steps
        self.assertEqual(
            stored,
            [
                {
                    "type": "exec",
                    "container": "${node:app}",
                    "cmd": ["tool", "user", "create", "-p", "a b", "-u", "x"],
                }
            ],
        )
        page = self.client.get(self.url)
        self.assertContains(page, "tool user create -p &#x27;a b&#x27; -u x")

    def test_stack_form_refuses_an_unclosed_quote(self) -> None:
        """422, naming the step; nothing stored."""
        step = {"type": "exec", "container": "${node:app}", "command": "echo 'x"}
        data = form_data(
            name=self.stack.name, instance_name="demo", steps=json.dumps([step]), api_url="http://x"
        )
        response = self.client.post(self.url, data)
        self.assertContains(response, "quote is not closed", status_code=422)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).steps, [])

    def test_pack_form_round_trip(self) -> None:
        """The pack page reads and writes the same way."""
        pack = make_pack("Kit", steps=[{"type": "exec", "container": "c", "cmd": ["a", "b c"]}])
        url = reverse("packs:detail", args=[pack.pk])
        self.assertContains(self.client.get(url), "a &#x27;b c&#x27;")
        text = json.dumps([{"type": "exec", "container": "c", "command": "x y \\\n z"}])
        self.assertEqual(
            self.client.post(
                url,
                {
                    "name": "Kit",
                    "description": "",
                    "steps": text,
                    "for_stacks": [s.pk for s in pack.for_stacks.all()],
                },
            ).status_code,
            302,
        )
        self.assertEqual(
            Pack.objects.get(pk=pack.pk).steps,
            [{"type": "exec", "container": "c", "cmd": ["x", "y", "z"]}],
        )
        response = self.client.post(
            url,
            {
                "name": "Kit",
                "description": "",
                "steps": json.dumps([{"type": "exec", "container": "c", "command": "a '"}]),
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_an_example_response_is_kept_on_a_request(self) -> None:
        """The optional example of the editor is allowed on an http step and stored."""
        step = {
            "type": "http",
            "path": "/x",
            "example": '{"id": 1}',
            "keep": [{"name": "i", "from": "$.id"}],
        }
        data = form_data(
            name=self.stack.name, instance_name="demo", steps=json.dumps([step]), api_url="http://x"
        )
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).steps[0]["example"], '{"id": 1}')
