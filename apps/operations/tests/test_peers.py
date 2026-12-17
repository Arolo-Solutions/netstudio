"""``${peer:<instance>:<kept value>}``, ``${generated:<name>}`` and the order of the
provisioning of instances that read each other (accounts of the application)."""

import json
from unittest import mock

from django.test import SimpleTestCase, TestCase

from apps.catalog.models import Stack
from apps.catalog.services import stack_definition
from apps.catalog.services.provision_steps import StepsContext, validate_steps
from apps.catalog.tests.test_stacks import make_stack as make_catalog_stack
from apps.labs.models import Lab, LabStack
from apps.labs.services import stack_render
from apps.operations.models import Operation
from apps.operations.services.deploy_files import daemon_payload
from apps.operations.services.provision import (
    GENERATED_PREFIX,
    KEY_DONE,
    KEY_PASSWORD,
    ProvisionRefused,
    auto_provision,
    build_payload,
    panel,
    peer_names,
    peer_status,
    provision,
    reset_instance,
)
from apps.operations.tests.test_provision import STEPS, ProvisionTestCase

TOKEN = "atl-" + "z" * 30
APP_STEPS = [
    {
        "type": "http",
        "method": "POST",
        "path": "/api/settings",
        "body": '{"token": "${peer:tool1:atlantic_token}", "who": "${instance}"}',
    },
    {
        "type": "exec",
        "container": "${node:app}",
        "cmd": ["sh", "-c", "echo ${generated:app_key}"],
    },
]
API = {"url": "http://10.0.0.5:8000", "auth": "Bearer ${peer:tool1:atlantic_token}"}


class PeerCase(ProvisionTestCase):
    """The lab has ``tool1`` (a tool that kept an atlantic token) and ``app1`` (reads it)."""

    def setUp(self) -> None:
        """A second instance, ``app1``, of a stack whose steps read the token of tool1."""
        super().setUp()
        definition = (
            "web: app\nmembers:\n  app:\n    template: linux\n    image: nginx:1.29-alpine\n"
            '    env: {ATLANTIC_TOKEN: "${peer:tool1:atlantic_token}"}\n'
            '    forwards: ["8000/tcp HTTP"]\n'
        )
        self.app_stack = make_catalog_stack("App", definition)
        Stack.objects.filter(pk=self.app_stack.pk).update(steps=APP_STEPS, api=API)
        self.app = LabStack(lab=self.lab, stack=self.app_stack, name="app1")
        self.app.take_snapshot(self.app_stack)
        self.app.save()
        from apps.catalog.models import Template
        from apps.labs.tests.helpers import make_node

        make_node(
            self.lab,
            Template.objects.get(slug="linux"),
            "app1",
            stack=self.app,
            stack_member="app",
            mgmt_ipv4="172.20.3.50",
            env={"ATLANTIC_TOKEN": "${peer:tool1:atlantic_token}"},
        )
        self.keep(self.instance, {"atlantic_token": TOKEN, "token": "tool-" + "t" * 30})

    def keep(self, instance: LabStack, values: dict, done: bool = True) -> None:
        """Set the kept values of ``instance``."""
        state = {KEY_PASSWORD: "p" * 24, **values}
        if done:
            state[KEY_DONE] = "2026-11-04T08:00:00"
        instance.set_provision_state(state)
        instance.save()

    def fresh(self) -> LabStack:
        """The app instance as stored."""
        return LabStack.objects.get(pk=self.app.pk)


class PlaceholderCheckTests(SimpleTestCase):
    """The checks of the stack form and of the steps."""

    def test_member_env_accepts_a_peer(self) -> None:
        """``${peer:..}`` is a placeholder of a member; a malformed one is refused."""
        for good in ["peer:maestro1:token", "peer:collector-2:atlantic_token"]:
            self.assertEqual(stack_definition.placeholder_problem(good, [], []), "", good)
        for bad in [
            "peer:",
            "peer:maestro1",
            "peer:Maestro1:token",
            "peer:a:b:c",
            "peer::x",
            "peer:a:1x",
        ]:
            self.assertIn("peer", stack_definition.placeholder_problem(bad, [], []), bad)

    def test_steps_accept_peer_and_generated(self) -> None:
        """The two variables pass; a malformed one is refused naming it."""
        body = "${peer:tool1:atlantic_token} ${generated:atlantic_password}"
        step = {"type": "http", "path": "/x", "body": body}
        self.assertEqual(validate_steps([step], StepsContext(members=set())), [])
        for text, part in [
            ("${peer:tool1}", "${peer:<instance>:<kept value>}"),
            ("${peer:Tool:x}", "peer"),
            ("${generated:Bad-Name}", "generated value"),
            ("${generated:}", "generated value"),
        ]:
            with self.subTest(text=text):
                errors = validate_steps([{"type": "http", "path": "/x", "body": text}])
                self.assertTrue(errors and part in errors[0], errors)


class StartTimeTests(PeerCase):
    """Peers in the environment of the members, resolved when the lab starts."""

    def context(self) -> stack_render.StackContext:
        """The context of the app instance for a start."""
        return stack_render.lab_contexts(self.lab, secrets=True)[self.app.pk]

    def test_resolved_from_the_other_instance(self) -> None:
        """The value of tool1 reaches the environment of app1."""
        context = self.context()
        self.assertEqual(context.peers["tool1"]["atlantic_token"], TOKEN)
        self.assertNotIn("app1", context.peers, "an instance is not its own peer")
        self.assertEqual(
            stack_render.resolve("T=${peer:tool1:atlantic_token}", context), f"T={TOKEN}"
        )

    def test_missing_value_is_empty_and_reported_without_the_value(self) -> None:
        """No value yet: empty, and the start log names the placeholder, never a value."""
        self.keep(self.instance, {}, done=False)
        context = self.context()
        self.assertEqual(stack_render.resolve("T=${peer:tool1:atlantic_token}", context), "T=")
        self.assertEqual(
            stack_render.missing_peers("${peer:tool1:atlantic_token}", context),
            ["${peer:tool1:atlantic_token}"],
        )
        lines = stack_render.peer_warnings(self.lab)
        self.assertEqual(len(lines), 1)
        self.assertIn("app1: ${peer:tool1:atlantic_token} has no value yet", lines[0])

    def test_no_warning_when_the_value_exists(self) -> None:
        """A kept value: nothing to say."""
        self.assertEqual(stack_render.peer_warnings(self.lab), [])

    def test_a_peer_makes_the_file_and_the_yaml_sealed(self) -> None:
        """Like a secret: a file or a topology that holds a peer value is sealed in the job."""
        self.assertTrue(stack_render.uses_secret("x ${peer:a:b}"))
        self.assertTrue(stack_render.has_secrets(self.lab))
        LabStack.objects.filter(pk=self.app.pk).delete()
        LabStack.objects.filter(pk=self.instance.pk).update(secret_names=[])
        self.assertFalse(stack_render.has_secrets(self.lab), "no secret, no peer: nothing to seal")

    def test_the_start_yaml_is_sealed_and_has_the_value(self) -> None:
        """The stored start job holds no token; the daemon's copy has it in the environment."""
        from apps.operations.services.labs import _deploy_payload

        payload = _deploy_payload(self.lab)
        self.assertNotIn(TOKEN, json.dumps(payload))
        self.assertIn("yaml_encrypted", payload)
        self.assertIn(TOKEN, daemon_payload(payload)["yaml"])

    def test_a_start_logs_the_missing_peer(self) -> None:
        """The start operation's log says a peer is empty, without a value."""
        from apps.operations.services.labs import start_lab

        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        self.keep(self.instance, {}, done=False)
        with mock.patch("apps.operations.services.labs.unsendable_images", return_value=""):
            operation = start_lab(self.lab, self.owner)
        log = Operation.objects.get(pk=operation.pk).log
        self.assertIn("${peer:tool1:atlantic_token} has no value yet", log)
        self.assertNotIn(TOKEN, log)


class StepsTests(PeerCase):
    """Peers and generated values in the steps of the provisioning job."""

    def test_the_value_is_in_the_steps_the_api_header_and_the_mask(self) -> None:
        """Resolved in the steps and the API header, and masked."""
        payload, mask = build_payload(self.fresh())
        self.assertEqual(json.loads(payload["steps"][0]["body"])["token"], TOKEN)
        self.assertEqual(payload["auth"], f"Bearer {TOKEN}")
        self.assertIn(TOKEN, mask)
        self.assertEqual(payload["mask"], sorted(set(payload["mask"])))

    def test_never_in_clear_in_what_is_stored(self) -> None:
        """Not in the stored job, the operation log, the stored result or the other instance's
        results; the daemon's copy has it."""
        self.app_member_ips()
        operation = provision(self.fresh(), self.owner)
        job = operation.jobs.get()
        stored = json.dumps(job.payload)
        self.assertNotIn(TOKEN, stored)
        self.assertNotIn(TOKEN, Operation.objects.get(pk=operation.pk).log)
        self.assertIn(TOKEN, json.dumps(daemon_payload(job.payload)))

    def app_member_ips(self) -> None:
        """The app member has a management address (the steps read ``${node:app}``)."""
        from apps.labs.models import Node

        Node.objects.filter(lab=self.lab, stack_member="app").update(mgmt_ipv4="172.20.3.50")

    def test_refusals_say_what_to_do(self) -> None:
        """No such instance; no such value; a value not kept yet; one that cannot be read."""
        Stack.objects.filter(pk=self.app_stack.pk).update(
            steps=[{"type": "http", "path": "/x", "body": "${peer:nothere:token}"}]
        )
        with self.assertRaises(ProvisionRefused) as context:
            build_payload(self.fresh())
        self.assertIn("has no instance 'nothere'", str(context.exception))
        self.assertIn("tool1", str(context.exception), "the instances of the lab are listed")
        Stack.objects.filter(pk=self.app_stack.pk).update(
            steps=[{"type": "http", "path": "/x", "body": "${peer:tool1:ghost}"}]
        )
        with self.assertRaises(ProvisionRefused) as context:
            build_payload(self.fresh())
        message = str(context.exception)
        self.assertIn("tool1 has not kept a value 'ghost'", message)
        self.assertIn("Provision tool1 first", message)
        self.assertNotIn(TOKEN, message)
        self.keep(self.instance, {})
        Stack.objects.filter(pk=self.app_stack.pk).update(steps=APP_STEPS)
        with self.assertRaisesMessage(ProvisionRefused, "has not kept a value"):
            build_payload(self.fresh())

    def test_the_done_marker_is_not_a_value(self) -> None:
        """``provisioned_at`` is bookkeeping, not something to read."""
        Stack.objects.filter(pk=self.app_stack.pk).update(
            steps=[{"type": "http", "path": "/x", "body": "${peer:tool1:provisioned_at}"}]
        )
        with self.assertRaisesMessage(ProvisionRefused, "has not kept a value"):
            build_payload(self.fresh())

    def test_a_secret_peer_value_is_masked_even_when_only_the_header_reads_it(self) -> None:
        """A peer read only in the API header still joins the mask."""
        Stack.objects.filter(pk=self.app_stack.pk).update(
            steps=[{"type": "wait", "container": "c"}]
        )
        payload, mask = build_payload(self.fresh())
        self.assertIn(TOKEN, mask)
        self.assertEqual(payload["auth"], f"Bearer {TOKEN}")

    def test_generated_values_are_made_once_kept_masked_and_forgotten_on_reset(self) -> None:
        """24 characters, stable between runs, masked, cleared by Back to the start state."""
        first, mask = build_payload(self.fresh())
        value = first["steps"][1]["cmd"][-1].removeprefix("echo ")
        self.assertEqual(len(value), 24)
        self.assertIn(value, mask)
        self.assertEqual(self.fresh().get_provision_state()[f"{GENERATED_PREFIX}app_key"], value)
        second, _ = build_payload(self.fresh())
        self.assertEqual(second["steps"][1]["cmd"][-1], f"echo {value}")
        self.assertNotIn(value, json.dumps(provision(self.fresh(), self.owner).jobs.get().payload))

    def test_generated_values_are_not_made_when_no_step_reads_them(self) -> None:
        """A sequence without ``${generated:..}`` keeps nothing of the kind."""
        build_payload(LabStack.objects.get(pk=self.instance.pk))
        state = LabStack.objects.get(pk=self.instance.pk).get_provision_state()
        self.assertFalse([k for k in state if k.startswith(GENERATED_PREFIX)])

    def test_reset_forgets_generated_values(self) -> None:
        """Back to the start state clears them with the rest, so a new one is made."""
        from django.utils import timezone

        from apps.labs.models import NodeVolume

        steps = [*STEPS, {"type": "exec", "container": "c", "cmd": ["echo", "${generated:k}"]}]
        Stack.objects.filter(pk=self.stack.pk).update(steps=steps)
        tool = LabStack.objects.get(pk=self.instance.pk)
        first, _ = build_payload(tool)
        at = len(STEPS)
        before = first["steps"][at]["cmd"][-1]
        self.assertEqual(len(before), 24)
        NodeVolume.objects.filter(node__stack=tool).update(created_on_host_at=timezone.now())
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        reset_instance(tool, self.owner)
        self.assertEqual(LabStack.objects.get(pk=tool.pk).get_provision_state(), {})
        again, _ = build_payload(LabStack.objects.get(pk=tool.pk))
        self.assertNotEqual(again["steps"][at]["cmd"][-1], before)


class OrderTests(PeerCase):
    """The application is provisioned after the tools it reads."""

    def test_dependencies(self) -> None:
        """app1 reads tool1; tool1 reads nothing."""
        self.assertEqual(peer_names(self.fresh()), ["tool1"])
        self.assertEqual(peer_names(LabStack.objects.get(pk=self.instance.pk)), [])
        self.assertEqual(
            peer_status(self.fresh()), [{"name": "tool1", "exists": True, "provisioned": True}]
        )

    def test_the_tool_goes_first_then_the_app(self) -> None:
        """Neither provisioned: the tool is queued; when it succeeds, the app follows."""
        from apps.operations.provision_results import end_provision
        from apps.operations.tests.test_provision import run

        self.keep(self.instance, {}, done=False)
        queued = auto_provision(self.lab)
        self.assertEqual([op.options["instance"] for op in queued], ["tool1"])
        run(queued[0], "succeeded", {"steps": [], "captured": {"atlantic_token": TOKEN}})
        end_provision(Operation.objects.get(pk=queued[0].pk))
        nxt = Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exclude(pk=queued[0].pk)
        self.assertEqual([op.options["instance"] for op in nxt], ["app1"])
        self.assertIn(TOKEN, json.dumps(daemon_payload(nxt.get().jobs.get().payload)))

    def test_the_app_waits_when_the_tool_failed(self) -> None:
        """A tool that is not provisioned keeps the app waiting: nothing queued for it."""
        from apps.catalog.services import packs
        from apps.labs.models import LabPack

        self.keep(self.instance, {}, done=False)
        Stack.objects.filter(pk=self.stack.pk).update(steps=[])
        packs.set_stack_packs(self.stack, [])
        LabPack.objects.filter(lab=self.lab).delete()
        self.assertEqual(auto_provision(self.lab), [], "no provisioning on tool1, app1 waits")

    def test_a_dependency_missing_from_the_lab_blocks_the_app(self) -> None:
        """An instance the lab does not have is never provisioned: waiting, not an error."""
        Stack.objects.filter(pk=self.app_stack.pk).update(
            steps=[{"type": "http", "path": "/x", "body": "${peer:ghost:token}"}]
        )
        LabStack.objects.filter(pk=self.instance.pk).delete()
        self.assertEqual(auto_provision(self.lab), [])

    def test_provision_by_hand_before_the_tool_says_why(self) -> None:
        """Provision on the app before its tool: a clear refusal, nothing queued."""
        self.keep(self.instance, {}, done=False)
        with self.assertRaisesMessage(ProvisionRefused, "Provision tool1 first"):
            provision(self.fresh(), self.owner)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())

    def test_panel_says_it_comes_after_the_tools(self) -> None:
        """The panel lists what the app needs, with their state, and blocks Provision until then."""
        self.keep(self.instance, {}, done=False)
        data = panel(self.fresh(), can_write=True)
        self.assertEqual(data["needs"], [{"name": "tool1", "exists": True, "provisioned": False}])
        self.assertIn("Provision tool1 first", data["blocker"])
        self.keep(self.instance, {"atlantic_token": TOKEN})
        self.assertEqual(panel(self.fresh(), can_write=True)["blocker"], "")

    def test_the_tool_itself_has_no_needs(self) -> None:
        """A tool that reads nothing shows no such note."""
        self.assertEqual(panel(LabStack.objects.get(pk=self.instance.pk), True)["needs"], [])


class ShippedAccountTests(TestCase):
    """The shipped Collector and Maestro no longer create the atlantic account (a pack does)."""

    def test_no_atlantic_step_in_the_shipped_stacks(self) -> None:
        """Neither stack creates the account nor keeps ``atlantic_token``; netstudio's stays."""
        for slug in ["prelude-collector", "prelude-maestro"]:
            with self.subTest(slug=slug):
                steps = Stack.objects.get(slug=slug).steps
                names = [s.get("name") for s in steps]
                self.assertNotIn("Create the atlantic account", names)
                self.assertNotIn("Get the API token of the atlantic account", names)
                self.assertIn("Get the API token of the account", names)
                for step in steps:
                    self.assertNotEqual(step.get("skip_if_kept"), "atlantic_token")
                    self.assertNotIn(
                        "atlantic_token", [k.get("name") for k in step.get("keep") or []]
                    )
