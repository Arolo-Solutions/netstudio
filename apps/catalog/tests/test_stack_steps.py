"""Tests of the provisioning settings on the stack form (provisioning 2.3)."""

import json

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Stack
from apps.catalog.services import packs
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_packs import make_pack
from apps.catalog.tests.test_stacks import form_data, make_stack

WAIT = {"type": "wait", "container": "${node:db}", "timeout": 60}
CALL = {"type": "http", "method": "POST", "path": "/api/v1/x", "body": "{}", "accept": [409]}


class StackStepsFormTests(TestCase):
    """Steps and API settings are saved with the stack and checked with its members and packs."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a stack."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.stack = make_stack()
        cls.url = reverse("stacks:detail", args=[cls.stack.pk])

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def post(self, **extra):
        """Post the stack form with ``extra`` on top."""
        return self.client.post(
            self.url, form_data(name=self.stack.name, instance_name="demo", **extra)
        )

    def test_saved_with_api_settings(self) -> None:
        """Steps and the API address, auth and TLS flag are stored."""
        response = self.post(
            steps=json.dumps([WAIT, CALL]),
            api_url="https://${ip:app}:4030",
            api_auth="Bearer ${capture:token}",
            api_insecure="on",
        )
        self.assertEqual(response.status_code, 302)
        stack = Stack.objects.get(pk=self.stack.pk)
        self.assertEqual(stack.steps, [WAIT, CALL])
        self.assertEqual(
            stack.api,
            {
                "url": "https://${ip:app}:4030",
                "auth": "Bearer ${capture:token}",
                "insecure_tls": True,
            },
        )

    def test_page_shows_editor_input(self) -> None:
        """The page carries the hidden JSON input the editor reads, filled with the steps."""
        self.post(steps=json.dumps([WAIT]), api_url="http://${ip:app}:1")
        page = self.client.get(self.url)
        self.assertContains(page, "data-steps-input")
        self.assertContains(page, "steps-editor.js")
        self.assertContains(page, "&quot;type&quot;: &quot;wait&quot;")

    def test_errors_name_the_step(self) -> None:
        """A bad step, an unknown member or secret, bad JSON: 422 and nothing stored."""
        for steps, part in [
            ("[{oops", "not valid JSON"),
            (json.dumps([{"type": "exec", "container": "c"}]), "steps[0]"),
            (json.dumps([{**WAIT, "container": "${node:nope}"}]), "no member &#x27;nope&#x27;"),
            (json.dumps([{**CALL, "body": "${secret:nope}"}]), "no secret &#x27;nope&#x27;"),
            (json.dumps([{**CALL, "file": "x.json"}]), "do not have"),
        ]:
            with self.subTest(part=part):
                response = self.post(steps=steps, api_url="http://x")
                self.assertContains(response, part, status_code=422)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).steps, [])

    def test_api_request_steps_need_an_api_address(self) -> None:
        """An http step without an API address is refused: the daemon would have nowhere to
        call. wait and exec steps need none."""
        http = {"type": "http", "name": "Ping", "method": "GET", "path": "/api/ping"}
        loop = {"type": "foreach", "name": "Routers", "each": "routers", "steps": [http]}
        for steps in ([http], [loop]):
            with self.subTest(steps=steps[0]["type"]):
                response = self.post(steps=json.dumps(steps))
                self.assertContains(response, "API address", status_code=422)
        self.assertEqual(self.post(steps=json.dumps([WAIT])).status_code, 302)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).steps[0]["type"], "wait")

    def test_wait_only_needs_no_address_when_empty(self) -> None:
        """No steps and no address is a valid stack with no provisioning."""
        self.assertEqual(self.post().status_code, 302)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).api, {})

    def test_the_stack_form_checks_no_pack(self) -> None:
        """A stack applies no pack (owner, 2026-11-04): a posted pack is ignored, its steps are
        checked when an instance adds it."""
        pack = make_pack("Kit", steps=[{**WAIT, "container": "${node:ghost}"}])
        self.assertEqual(self.post(**{f"pack_{pack.pk}": "1"}).status_code, 302)

    def test_a_stack_step_cannot_send_a_pack_file(self) -> None:
        """The files of a pack are for the steps of that pack, not for the steps of the stack."""
        pack = make_pack("Kit")
        packs.put_file(pack, "m.tar.gz", b"x")
        send = {"type": "http", "method": "POST", "path": "/i", "file": "m.tar.gz", "field": "f"}
        data = {"steps": json.dumps([send]), "api_url": "http://x"}
        self.assertEqual(self.post(**data).status_code, 422)
        self.assertEqual(self.post(**data, **{f"pack_{pack.pk}": "1"}).status_code, 422)
