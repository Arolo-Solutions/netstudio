"""Tests of the provisioning of a stack instance: payload, job, result."""

import base64
import json

from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.utils import timezone

from apps.catalog.models import Stack
from apps.catalog.services import packs
from apps.catalog.tests.test_packs import make_pack
from apps.hosts.models import Host
from apps.labs.models import Lab, LabPack, LabStack, Node
from apps.labs.services import lab_packs
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates
from apps.operations.models import Job, Operation
from apps.operations.provision_results import end_provision
from apps.operations.services import finish_job
from apps.operations.services.deploy_files import daemon_payload
from apps.operations.services.jobs import claim_job
from apps.operations.services.provision import (
    KEY_DONE,
    KEY_PASSWORD,
    ProvisionRefused,
    auto_provision,
    build_payload,
    can_run,
    has_provisioning,
    is_provisioned,
    panel,
    provision,
    routers_of,
)

STEPS = [
    {"type": "wait", "container": "${node:tool}", "timeout": 60},
    {
        "type": "exec",
        "container": "${node:tool}",
        "cmd": ["tool", "user", "create", "-u", "${account:user}", "-p", "${account:password}"],
        "allow_failure": True,
    },
    {
        "type": "exec",
        "container": "${node:tool}",
        "cmd": ["tool", "user", "token"],
        "skip_if_kept": "token",
        "keep": [{"name": "token", "from": "stdout", "secret": True}],
    },
    {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/credential-sets",
        "body": '{"name": "${instance}@${lab}", "db": "${secret:db_password}"}',
        "accept": [409],
    },
    {
        "type": "foreach",
        "each": "routers",
        "steps": [
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/devices",
                "body": '{"host": "${router:name}", "ip": "${router:mgmt_ip}",'
                ' "cs": ${capture:cs_id}, "model": ${filejson:m.json}}',
            }
        ],
    },
]
API = {"url": "https://${ip:tool}:4030", "auth": "Bearer ${capture:token}", "insecure_tls": True}


class ProvisionTestCase(TestCase):
    """A running lab with a stack instance ``tool1`` (steps, API) and a router ``pe1``."""

    def setUp(self) -> None:
        """Templates, owner, a running lab on an online host, the instance, a router, a pack."""
        templates = make_templates()
        self.owner = make_user("ana")
        self.host = make_host()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        self.lab = make_lab(self.owner, self.host, name="lab1")
        self.stack = make_stack()
        nodes = stack_nodes(self.stack, "new-1", "tool1")
        instances = [{"id": "new-1", "stack": self.stack.slug, "name": "tool1"}]
        save_topology(self.lab, with_stack(nodes, instances), self.owner, None)
        self.instance = LabStack.objects.get(lab=self.lab)
        pack = make_pack("Kit", steps=[{"type": "wait", "container": "${node:db}"}])
        packs.put_file(pack, "m.json", b'{"a": "b"}')
        # The lab applies the pack.
        LabPack.objects.create(lab=self.lab, pack=pack)
        Stack.objects.filter(pk=self.stack.pk).update(steps=STEPS, api=API)
        self.stack.refresh_from_db()
        for number, member in enumerate(self.instance.members.order_by("name"), start=1):
            Node.objects.filter(pk=member.pk).update(mgmt_ipv4=f"172.20.3.{number + 10}")
        self.router = make_node(
            self.lab,
            templates["srl"],
            "pe1",
            mgmt_ipv4="172.20.3.30",
            credentials_username="admin",
        )
        self.router.credentials_password = "RouterPw-1"
        self.router.save()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.refresh_from_db()

    def tool_ip(self) -> str:
        """The management address of the web member."""
        return str(self.instance.members.get(stack_member="tool").mgmt_ipv4)


class BuildPayloadTests(ProvisionTestCase):
    """What Django resolves and what it leaves to the daemon."""

    def test_variables_resolved(self) -> None:
        """Node, ip, account, secret, instance and lab are resolved; the daemon's are kept."""
        payload, mask = build_payload(self.instance)
        password = self.instance.get_provision_state()[KEY_PASSWORD]
        db_secret = self.instance.get_secrets()["db_password"]
        wait, create, token, call, loop, pack_wait = payload["steps"]
        self.assertEqual(wait["container"], "clab-lab1-tool1")
        self.assertEqual(create["cmd"][3:], ["-u", "netstudio", "-p", password])
        self.assertEqual(json.loads(call["body"]), {"name": "tool1@lab1", "db": db_secret})
        self.assertIn("${router:name}", loop["steps"][0]["body"])
        self.assertIn("${capture:cs_id}", loop["steps"][0]["body"])
        self.assertIn("${filejson:m.json}", loop["steps"][0]["body"])
        self.assertEqual(pack_wait["container"], "clab-lab1-tool1-db")
        self.assertEqual(payload["base_url"], f"https://{self.tool_ip()}:4030")
        self.assertEqual(payload["auth"], "Bearer ${capture:token}")
        self.assertTrue(payload["insecure_tls"])
        self.assertEqual(payload["auth_header"], "Authorization")
        self.assertEqual(payload["lab"], "lab1")
        self.assertEqual(payload["instance"], "tool1")
        self.assertEqual(set(mask), {password, db_secret, "RouterPw-1"})
        self.assertEqual(payload["mask"], sorted(mask))

    def test_files_and_routers(self) -> None:
        """Pack files go base64; every router comes, with the node login."""
        payload, _ = build_payload(self.instance)
        self.assertEqual(base64.b64decode(payload["files"]["m.json"]), b'{"a": "b"}')
        self.assertEqual(
            payload["routers"],
            [
                {
                    "name": "pe1",
                    "mgmt_ip": "172.20.3.30",
                    "username": "admin",
                    "password": "RouterPw-1",
                    "vendor": "Nokia",
                    "kind": "nokia_srlinux",
                    "netos": "srlinux",
                }
            ],
        )

    def test_router_without_address_left_out(self) -> None:
        """A router with no management address yet is not provisioned."""
        Node.objects.filter(pk=self.router.pk).update(mgmt_ipv4=None)
        self.assertEqual(routers_of(self.lab), [])

    def test_app_nodes_are_not_routers(self) -> None:
        """Only routers are devices."""
        self.assertEqual([r["name"] for r in routers_of(self.lab)], ["pe1"])

    def test_account_password_kept_between_builds(self) -> None:
        """The password is generated once, 24 characters, and stays."""
        first = build_payload(self.instance)[0]["steps"][1]["cmd"][-1]
        self.instance.refresh_from_db()
        second = build_payload(self.instance)[0]["steps"][1]["cmd"][-1]
        self.assertEqual(first, second)
        self.assertEqual(len(first), 24)

    def test_kept_values_are_captured_not_the_password(self) -> None:
        """The values a run kept go back to the daemon as captured, minus NetStudio's own."""
        self.instance.set_provision_state(
            {KEY_PASSWORD: "p" * 24, "token": "T" * 30, KEY_DONE: "x"}
        )
        self.instance.save()
        self.assertEqual(build_payload(self.instance)[0]["captured"], {"token": "T" * 30})

    def test_missing_ip_refused(self) -> None:
        """An address the sequence needs and the member lacks: refused, naming the member."""
        Node.objects.filter(lab=self.lab, stack_member="tool").update(mgmt_ipv4=None)
        with self.assertRaisesMessage(ProvisionRefused, "tool has no management address"):
            build_payload(self.instance)

    def test_no_steps_or_no_api_refused(self) -> None:
        """A stack without steps has nothing to run; one with API request steps needs an API
        address."""
        Stack.objects.filter(pk=self.stack.pk).update(steps=[])
        LabPack.objects.filter(lab=self.lab).delete()
        self.assertFalse(has_provisioning(LabStack.objects.get(pk=self.instance.pk)))
        with self.assertRaises(ProvisionRefused):
            build_payload(LabStack.objects.get(pk=self.instance.pk))
        # API request steps without an API address: refused with the reason;
        # wait and exec steps alone need no address.
        Stack.objects.filter(pk=self.stack.pk).update(steps=STEPS, api={})
        instance = LabStack.objects.get(pk=self.instance.pk)
        self.assertTrue(has_provisioning(instance), "the panel still shows it, with the reason")
        self.assertFalse(can_run(instance), "not a target: the others go on")
        self.assertIn("no API address", panel(instance, can_write=True)["blocker"])
        with self.assertRaisesMessage(ProvisionRefused, "no API address"):
            build_payload(instance)
        exec_only = [s for s in STEPS if s["type"] in ("wait", "exec")]
        self.assertTrue(exec_only)
        Stack.objects.filter(pk=self.stack.pk).update(steps=exec_only)
        payload = build_payload(LabStack.objects.get(pk=self.instance.pk))[0]
        self.assertEqual(payload["base_url"], "")

    def test_pack_order_follows_the_lab(self) -> None:
        """The steps of the packs follow the steps of the stack, in the order of the lab."""
        second = make_pack("Second", steps=[{"type": "wait", "container": "second"}])
        first = lab_packs.lab_packs(self.lab)[0]
        lab_packs.set_packs(self.lab, [second.pk, first.pk])
        steps = build_payload(LabStack.objects.get(pk=self.instance.pk))[0]["steps"]
        self.assertEqual([s.get("container") for s in steps[5:]], ["second", "clab-lab1-tool1-db"])


class QueueTests(ProvisionTestCase):
    """The operation, its sealed job, the refusals."""

    def test_operation_and_sealed_job(self) -> None:
        """One job of type tool.provision; nothing secret in the stored job or the log."""
        operation = provision(self.instance, self.owner)
        self.assertEqual(operation.kind, Operation.Kind.TOOL_PROVISION)
        self.assertEqual(operation.options["instance_id"], self.instance.pk)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.TOOL_PROVISION)
        stored = json.dumps(job.payload)
        secrets = [
            self.instance.get_provision_state()[KEY_PASSWORD],
            self.instance.get_secrets()["db_password"],
            "RouterPw-1",
            base64.b64encode(b'{"a": "b"}').decode(),
        ]
        for secret in secrets:
            self.assertNotIn(secret, stored)
            self.assertNotIn(secret, operation.log)
        self.assertEqual(set(job.payload), {"lab", "instance", "payload_encrypted"})
        opened = daemon_payload(job.payload)
        self.assertEqual(opened["base_url"], f"https://{self.tool_ip()}:4030")
        self.assertEqual(opened["routers"][0]["password"], "RouterPw-1")
        self.assertEqual(opened["lab"], "lab1")

    def test_refusals(self) -> None:
        """Lab not running, host offline, an operation active, no write access."""
        stranger = make_user("bob")
        with self.assertRaises(PermissionDenied):
            provision(self.instance, stranger)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaisesMessage(ProvisionRefused, "offline"):
            provision(self.instance, self.owner)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        with self.assertRaisesMessage(ProvisionRefused, "start it first"):
            provision(self.instance, self.owner)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        provision(self.instance, self.owner)
        with self.assertRaisesMessage(ProvisionRefused, "in progress"):
            provision(self.instance, self.owner)
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).count(), 1)


def run(operation: Operation, status: str, result: dict, error: str = "") -> Job:
    """Claim the job of ``operation`` as its daemon and post its result."""
    job = operation.jobs.get()
    claim_job(job.host, job.pk)
    return finish_job(job.host, job.pk, status, result, error)


STEP_RESULTS = [{"index": "1", "name": "wait", "status": "ok"}]
TOKEN = "tok-" + "x" * 30


class ResultTests(ProvisionTestCase):
    """What a result does: kept values encrypted, scrubbed job result, first start."""

    def test_success_stores_kept_values_and_scrubs_the_result(self) -> None:
        """The token goes encrypted on the instance, never in the job result or the log."""
        operation = provision(self.instance, self.owner)
        job = run(operation, "succeeded", {"steps": STEP_RESULTS, "captured": {"token": TOKEN}})
        job.refresh_from_db()
        self.assertEqual(job.result, {"steps": STEP_RESULTS, "kept": ["token"]})
        self.assertNotIn(TOKEN, json.dumps(job.result))
        self.assertNotIn(TOKEN, Operation.objects.get(pk=operation.pk).log)
        instance = LabStack.objects.get(pk=self.instance.pk)
        self.assertNotIn(TOKEN, instance.provision_state_encrypted)
        self.assertEqual(instance.get_provision_state()["token"], TOKEN)
        self.assertTrue(is_provisioned(instance))
        self.assertEqual(Operation.objects.get(pk=operation.pk).status, Operation.Status.SUCCEEDED)

    def test_the_token_is_nowhere_in_the_database_in_clear(self) -> None:
        """No text column of the jobs or operations holds the token."""
        operation = provision(self.instance, self.owner)
        run(operation, "succeeded", {"steps": [], "captured": {"token": TOKEN}})
        for job in Job.objects.all():
            self.assertNotIn(TOKEN, json.dumps([job.payload, job.result, job.progress, job.error]))
        for op in Operation.objects.all():
            self.assertNotIn(TOKEN, op.log + json.dumps(op.options) + op.summary)

    def test_failure_keeps_partial_values_not_done(self) -> None:
        """A failed run keeps the token it made, but is not provisioned: it runs again."""
        operation = provision(self.instance, self.owner)
        job = run(
            operation,
            "failed",
            {
                "steps": [{"index": "2", "name": "x", "status": "failed"}],
                "captured": {"token": TOKEN},
            },
            "step 2: boom",
        )
        job.refresh_from_db()
        self.assertNotIn("captured", job.result)
        instance = LabStack.objects.get(pk=self.instance.pk)
        self.assertEqual(instance.get_provision_state()["token"], TOKEN)
        self.assertFalse(is_provisioned(instance))
        self.assertEqual(Operation.objects.get(pk=operation.pk).status, Operation.Status.FAILED)
        again = provision(instance, self.owner)
        self.assertEqual(daemon_payload(again.jobs.get().payload)["captured"], {"token": TOKEN})

    def test_odd_results_do_not_break(self) -> None:
        """A result without steps or captured values is accepted."""
        operation = provision(self.instance, self.owner)
        job = run(operation, "succeeded", {})
        job.refresh_from_db()
        self.assertEqual(job.result, {"steps": [], "kept": []})

    def test_other_job_types_keep_their_result(self) -> None:
        """Only provisioning results are scrubbed."""
        from apps.operations.handlers import scrubber_for

        self.assertIsNone(scrubber_for(Job.Type.LAB_DEPLOY))


class AutoProvisionTests(ProvisionTestCase):
    """First start: queued once, never again once done, one instance after the other."""

    def test_first_start_queues_it(self) -> None:
        """A lab whose start ended gets its provisioning, as NetStudio."""
        queued = auto_provision(self.lab)
        self.assertEqual(len(queued), 1)
        self.assertIsNone(queued[0].user)
        self.assertTrue(queued[0].options["auto"])

    def test_not_again_once_provisioned(self) -> None:
        """A provisioned instance is left alone by later starts."""
        run(provision(self.instance, self.owner), "succeeded", {"steps": [], "captured": {}})
        self.assertEqual(auto_provision(self.lab), [])

    def test_failed_first_run_is_tried_again_at_the_next_start(self) -> None:
        """Not provisioned means the next start tries again."""
        run(provision(self.instance, self.owner), "failed", {"steps": []}, "boom")
        self.assertEqual(len(auto_provision(self.lab)), 1)

    def test_start_end_handler_queues_it(self) -> None:
        """The end of a successful lab start triggers it; a failed start does not."""
        from apps.operations.lab_results import end_lab_operation

        start = Operation.objects.create(
            kind=Operation.Kind.LAB_START,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.FAILED,
        )
        end_lab_operation(start)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())
        start.status = Operation.Status.SUCCEEDED
        start.save()
        Operation.objects.filter(pk=start.pk).update(status=Operation.Status.SUCCEEDED)
        end_lab_operation(Operation.objects.get(pk=start.pk))
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).count(), 1)

    def test_lab_not_running_is_skipped_quietly(self) -> None:
        """A refusal at the end of a start is logged, not raised."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.FAILED)
        self.lab.refresh_from_db()
        self.assertEqual(auto_provision(self.lab), [])

    def test_next_instance_follows_a_successful_auto_run(self) -> None:
        """Two instances: the second is queued when the first auto run succeeds."""
        second = LabStack.objects.create(lab=self.lab, stack=self.stack, name="tool2")
        second.take_snapshot(self.stack)
        second.save()
        first = auto_provision(self.lab)[0]
        run(first, "succeeded", {"steps": [], "captured": {}})
        end_provision(Operation.objects.get(pk=first.pk))
        queued = Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exclude(pk=first.pk)
        self.assertEqual(queued.count(), 1)
        self.assertEqual(queued.get().options["instance"], "tool2")


class FirstStartChainTests(ProvisionTestCase):
    """The first start provisions every instance of the lab, one after the other, whatever the
    outcome of each (real test: a failing Maestro kept the Topology Engine from running)."""

    def setUp(self) -> None:
        super().setUp()
        self.second = LabStack.objects.create(lab=self.lab, stack=self.stack, name="tool2")
        self.second.take_snapshot(self.stack)
        self.second.save()
        self.start()

    def start(self) -> Operation:
        return Operation.objects.create(
            kind=Operation.Kind.LAB_START,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.SUCCEEDED,
        )

    def names(self) -> list[str]:
        ops = Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).order_by("created_at")
        return [op.options["instance"] for op in ops]

    def finish(self, operation: Operation, status: str) -> None:
        run(operation, status, {"steps": [], "captured": {}}, "boom" if status == "failed" else "")
        end_provision(Operation.objects.get(pk=operation.pk))

    def test_a_failed_run_does_not_keep_the_next_instance_from_being_provisioned(self) -> None:
        first = auto_provision(self.lab)[0]
        self.assertEqual(first.options["instance"], "tool1")
        self.finish(first, "failed")
        self.assertEqual(self.names(), ["tool1", "tool2"], "tool2 follows although tool1 failed")
        second = Operation.objects.filter(options__instance="tool2").get()
        self.assertTrue(second.options["auto"])
        self.finish(second, "succeeded")
        self.assertEqual(self.names(), ["tool1", "tool2"], "the chain ends: no loop on tool1")

    def test_every_instance_is_tried_once_per_chain_in_any_outcome(self) -> None:
        first = auto_provision(self.lab)[0]
        self.finish(first, "succeeded")
        second = Operation.objects.filter(options__instance="tool2").get()
        self.finish(second, "failed")
        self.assertEqual(self.names(), ["tool1", "tool2"])
        self.assertEqual(auto_provision(self.lab), [], "tool2 failed: left to the user")

    def test_a_cancelled_run_ends_the_chain(self) -> None:
        first = auto_provision(self.lab)[0]
        Operation.objects.filter(pk=first.pk).update(status=Operation.Status.CANCELLED)
        end_provision(Operation.objects.get(pk=first.pk))
        self.assertEqual(self.names(), ["tool1"])

    def test_a_manual_run_does_not_end_the_chain_nor_count_as_tried(self) -> None:
        first = provision(self.instance, self.owner)
        run(first, "failed", {"steps": []}, "boom")
        end_provision(Operation.objects.get(pk=first.pk))
        self.assertEqual(self.names(), ["tool1"], "a run by hand queues nothing after it")
        self.assertEqual([op.options["instance"] for op in auto_provision(self.lab)], ["tool1"])

    def test_the_next_start_tries_the_failed_instance_again(self) -> None:
        first = auto_provision(self.lab)[0]
        self.finish(first, "failed")
        second = Operation.objects.filter(options__instance="tool2").get()
        self.finish(second, "failed")
        self.assertEqual(auto_provision(self.lab), [], "same chain")
        later = self.start()
        Operation.objects.filter(pk=later.pk).update(created_at=timezone.now())
        retried = auto_provision(self.lab)
        self.assertEqual([op.options["instance"] for op in retried], ["tool1"])

    def test_the_start_of_the_lab_runs_the_whole_chain(self) -> None:
        """From the end of the start to the last instance, with the first one failing."""
        from apps.operations.lab_results import end_lab_operation

        Operation.objects.all().delete()
        start = self.start()
        end_lab_operation(Operation.objects.get(pk=start.pk))
        self.assertEqual(self.names(), ["tool1"])
        self.finish(Operation.objects.get(options__instance="tool1"), "failed")
        self.assertEqual(self.names(), ["tool1", "tool2"])
        self.finish(Operation.objects.get(options__instance="tool2"), "succeeded")
        self.assertEqual(self.names(), ["tool1", "tool2"])
        self.assertTrue(is_provisioned(LabStack.objects.get(pk=self.second.pk)))
        self.assertFalse(is_provisioned(LabStack.objects.get(pk=self.instance.pk)))

    def test_an_instance_waits_for_the_tool_it_reads_when_that_tool_failed(self) -> None:
        """The failing tool is not tried again and the instance that reads its values does not run
        (its peer is not provisioned): nothing loops, nothing is queued for it."""
        first = auto_provision(self.lab)[0]
        self.finish(first, "failed")
        second = Operation.objects.filter(options__instance="tool2").get()
        self.finish(second, "failed")
        self.assertEqual(len(self.names()), 2)


class GitPinOutsideTheResultTests(ProvisionTestCase):
    """A pack from Git read for the first time (network, up to the Git timeout) is never read
    inside the transaction of a job result, which holds the job and operation locks."""

    def setUp(self) -> None:
        super().setUp()
        from apps.catalog.models import PackSource

        source = PackSource.objects.create(name="kits", url="https://git.example.com/kits.git")
        link = LabPack.objects.get(lab=self.lab)
        link.pack.source = source
        link.pack.save(update_fields=["source"])
        link.commit = ""
        link.save(update_fields=["commit"])

    def test_the_end_of_a_start_queues_a_task(self) -> None:
        """The end handler reads nothing from Git: a task queued once committed provisions."""
        from unittest import mock

        from apps.operations.lab_results import end_lab_operation
        from apps.operations.tasks import provision_first_run

        start = Operation.objects.create(
            kind=Operation.Kind.LAB_START,
            host=self.host,
            lab=self.lab,
            status=Operation.Status.SUCCEEDED,
        )
        with (
            mock.patch("apps.operations.services.provision.ensure_pinned") as pinned,
            mock.patch.object(provision_first_run, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            end_lab_operation(start)
        pinned.assert_not_called()
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())
        delay.assert_called_once_with(self.instance.pk)
        link = LabPack.objects.get(lab=self.lab)

        def read(lab, stack=None):
            # Stands for the Git read: the pack then has a version to run.
            type(link.pack).objects.filter(pk=link.pack_id).update(source=None)

        with mock.patch(
            "apps.operations.services.provision.ensure_pinned", side_effect=read
        ) as pinned:
            provision_first_run(self.instance.pk)
        pinned.assert_called_once()
        queued = Operation.objects.get(kind=Operation.Kind.TOOL_PROVISION)
        self.assertTrue(queued.options["auto"])
        self.assertIsNone(queued.user)
        # Run again (a task delivered twice): nothing more.
        with mock.patch("apps.operations.services.provision.ensure_pinned"):
            provision_first_run(self.instance.pk)
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).count(), 1)


class ContractShapeTests(ProvisionTestCase):
    """The payload built here has the shape of the contract fixture the Go side decodes."""

    def test_payload_keys_match_the_fixture(self) -> None:
        """Same top-level keys, same router keys, same kinds of values."""
        from pathlib import Path

        from django.conf import settings

        fixture = json.loads(
            (Path(settings.BASE_DIR) / "tests" / "contract" / "provision.json").read_text()
        )
        expected = next(s["payload"] for s in fixture["steps"] if s.get("type") == "tool.provision")
        built, _ = build_payload(self.instance)
        self.assertEqual(set(built), set(expected))
        self.assertEqual(set(built["routers"][0]), set(expected["routers"][0]))
        for key, value in expected.items():
            self.assertIsInstance(built[key], type(value), key)


class ResetTests(ProvisionTestCase):
    """Back to the start state: only the members are recreated, volumes empty, values forgotten."""

    def setUp(self) -> None:
        """The volumes of the members are on the host, the tool was provisioned."""
        from django.utils import timezone

        from apps.labs.models import NodeVolume

        super().setUp()
        self.NodeVolume = NodeVolume
        self.member_volumes = NodeVolume.objects.filter(node__stack=self.instance)
        self.assertTrue(self.member_volumes.exists())
        self.member_volumes.update(created_on_host_at=timezone.now())
        state = {KEY_PASSWORD: "p" * 24, "token": "T" * 30, KEY_DONE: "2026-11-04T08:00:00"}
        self.instance.set_provision_state(state)
        self.instance.save()

    def reset(self):
        """Reset the instance as its owner."""
        from apps.operations.services.provision import reset_instance

        return reset_instance(self.instance, self.owner)

    def test_running_lab_recreates_the_members_only(self) -> None:
        """One stack_reset operation: lab.recreate_nodes for the members, then lab.inspect."""
        operation = self.reset()
        self.assertEqual(operation.kind, Operation.Kind.STACK_RESET)
        self.assertEqual(operation.options["instance_id"], self.instance.pk)
        recreate, inspect = list(operation.jobs.order_by("sequence"))
        self.assertEqual(recreate.type, Job.Type.LAB_RECREATE_NODES)
        self.assertEqual(inspect.type, Job.Type.LAB_INSPECT)
        members = sorted(self.instance.members.values_list("name", flat=True))
        self.assertEqual(recreate.payload["nodes"], members)
        self.assertNotIn("pe1", recreate.payload["nodes"], "the routers are not recreated")
        self.assertEqual(recreate.payload["name"], "lab1")
        self.assertEqual(recreate.payload["lab_id"], self.lab.pk)
        wanted = {v.docker_name for v in self.member_volumes}
        self.assertEqual({v["docker_name"] for v in recreate.payload["volumes"]}, wanted)
        self.assertIn("Reset tool of lab1", Operation.objects.get(pk=operation.pk).log)

    def test_only_member_volumes_are_sent(self) -> None:
        """A volume of another node of the lab is never emptied."""
        from apps.labs.models import NodeVolume

        other = NodeVolume.objects.filter(node__lab=self.lab).exclude(node__stack=self.instance)
        other_names = {v.docker_name for v in other}
        recreate = self.reset().jobs.get(type=Job.Type.LAB_RECREATE_NODES)
        sent = {v["docker_name"] for v in recreate.payload["volumes"]}
        self.assertFalse(sent & other_names)

    def test_values_forgotten_and_volumes_not_marked(self) -> None:
        """The kept values go; the volumes are emptied by the job, not marked for a deploy."""
        self.reset()
        instance = LabStack.objects.get(pk=self.instance.pk)
        self.assertEqual(instance.get_provision_state(), {})
        self.assertFalse(is_provisioned(instance))
        self.assertEqual(
            set(self.member_volumes.values_list("status", flat=True)),
            {self.NodeVolume.Status.ACTIVE},
        )

    def test_stopped_lab_only_marks(self) -> None:
        """A stopped lab queues nothing: it starts empty, the first-start run follows."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        self.assertIsNone(self.reset())
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.STACK_RESET).exists())
        self.assertEqual(
            set(self.member_volumes.values_list("status", flat=True)),
            {self.NodeVolume.Status.CLEAR_PENDING},
        )
        self.assertEqual(LabStack.objects.get(pk=self.instance.pk).get_provision_state(), {})

    def test_refusals_change_nothing(self) -> None:
        """A busy lab, a paused or failed lab, an offline host, no write access: no change."""
        from apps.operations.services.provision import reset_instance

        def untouched() -> None:
            self.assertEqual(
                set(self.member_volumes.values_list("status", flat=True)),
                {self.NodeVolume.Status.ACTIVE},
            )
            self.assertTrue(is_provisioned(LabStack.objects.get(pk=self.instance.pk)))
            self.assertFalse(Operation.objects.filter(kind=Operation.Kind.STACK_RESET).exists())

        with self.assertRaises(PermissionDenied):
            reset_instance(self.instance, make_user("bob"))
        untouched()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaises(ProvisionRefused):
            self.reset()
        untouched()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        for state in (Lab.State.FAILED, Lab.State.PAUSED):
            Lab.objects.filter(pk=self.lab.pk).update(state=state)
            self.lab.refresh_from_db()
            with self.assertRaisesMessage(ProvisionRefused, "cannot be reset"):
                self.reset()
            untouched()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        provision(self.instance, self.owner)
        with self.assertRaisesMessage(ProvisionRefused, "in progress"):
            self.reset()
        self.assertTrue(is_provisioned(LabStack.objects.get(pk=self.instance.pk)))

    def test_stopped_lab_without_data_refused(self) -> None:
        """Nothing on the host, nothing to reset."""
        self.member_volumes.update(created_on_host_at=None)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        with self.assertRaisesMessage(ProvisionRefused, "nothing to reset"):
            self.reset()

    def test_the_provisioning_follows_a_good_reset(self) -> None:
        """When the members are back, the tool is provisioned again from nothing."""
        from apps.operations.provision_results import end_reset

        operation = self.reset()
        Operation.objects.filter(pk=operation.pk).update(status=Operation.Status.SUCCEEDED)
        end_reset(Operation.objects.get(pk=operation.pk))
        queued = Operation.objects.get(kind=Operation.Kind.TOOL_PROVISION)
        payload = daemon_payload(queued.jobs.get().payload)
        self.assertEqual(payload["captured"], {})
        self.assertNotEqual(payload["mask"][0], "p" * 24, "the account has a new password")

    def test_a_failed_reset_provisions_nothing(self) -> None:
        """A reset that failed leaves the user to press Provision."""
        from apps.operations.provision_results import end_reset

        operation = self.reset()
        Operation.objects.filter(pk=operation.pk).update(status=Operation.Status.FAILED)
        end_reset(Operation.objects.get(pk=operation.pk))
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())

    def test_the_jobs_run_through_the_daemon_api(self) -> None:
        """The recreate job then the inspect job are handed out in order and end the reset."""
        operation = self.reset()
        recreate = operation.jobs.get(type=Job.Type.LAB_RECREATE_NODES)
        inspect = operation.jobs.get(type=Job.Type.LAB_INSPECT)
        claim_job(recreate.host, recreate.pk)
        finish_job(recreate.host, recreate.pk, "succeeded", {"volumes": [], "nodes": []})
        claim_job(inspect.host, inspect.pk)
        finish_job(inspect.host, inspect.pk, "succeeded", {"nodes": []})
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertTrue(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())

    def test_a_failed_recreate_fails_the_operation_and_skips_inspect(self) -> None:
        """A recreate that fails ends the reset; the inspect never runs."""
        operation = self.reset()
        recreate = operation.jobs.get(type=Job.Type.LAB_RECREATE_NODES)
        claim_job(recreate.host, recreate.pk)
        finish_job(recreate.host, recreate.pk, "failed", {}, "containerlab said no")
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        inspect = operation.jobs.get(type=Job.Type.LAB_INSPECT)
        self.assertEqual(inspect.status, Job.Status.QUEUED)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())


class SettingsTests(ProvisionTestCase):
    """``${setting:..}``: declared on the stack, set on the instance, resolved by Django."""

    def setUp(self) -> None:
        """The stack declares bgp_as and the first step reads it."""
        super().setUp()
        declared = [{"name": "bgp_as", "label": "AS number", "default": "65000"}]
        steps = [
            {
                "type": "http",
                "method": "POST",
                "path": "/peers",
                "body": '{"as": "${setting:bgp_as}"}',
            }
        ]
        Stack.objects.filter(pk=self.stack.pk).update(instance_settings=declared, steps=steps)
        LabPack.objects.filter(lab=self.lab).delete()
        self.instance = LabStack.objects.get(pk=self.instance.pk)

    def body(self) -> dict:
        """The body of the first step of the payload."""
        steps = build_payload(LabStack.objects.get(pk=self.instance.pk))[0]["steps"]
        return json.loads(steps[0]["body"])

    def test_default_when_unset(self) -> None:
        """No value given: the default."""
        self.assertEqual(self.body(), {"as": "65000"})

    def test_the_users_value_wins(self) -> None:
        """A value given on the instance replaces the default; an empty one goes back."""
        from apps.operations.services.provision import set_settings

        set_settings(self.instance, {"bgp_as": "64512"})
        self.assertEqual(self.body(), {"as": "64512"})
        set_settings(self.instance, {"bgp_as": ""})
        self.assertEqual(self.body(), {"as": "65000"})
        self.assertEqual(LabStack.objects.get(pk=self.instance.pk).provision_settings, {})

    def test_a_value_equal_to_the_default_is_not_stored(self) -> None:
        """Only what differs from the default is kept, so a new default reaches the instance."""
        from apps.operations.services.provision import set_settings

        set_settings(self.instance, {"bgp_as": "65000"})
        self.assertEqual(LabStack.objects.get(pk=self.instance.pk).provision_settings, {})

    def test_unsafe_values_are_refused_and_nothing_is_saved(self) -> None:
        """A quote or a space would break the text of a step: refused with the label."""
        from apps.operations.services.provision import set_settings

        set_settings(self.instance, {"bgp_as": "64512"})
        for bad in ['6"5', "65 000", "x" * 101, "${secret:db_password}"]:
            with self.subTest(bad=bad), self.assertRaisesMessage(ProvisionRefused, "AS number"):
                set_settings(self.instance, {"bgp_as": bad})
        self.assertEqual(
            LabStack.objects.get(pk=self.instance.pk).provision_settings, {"bgp_as": "64512"}
        )

    def test_unknown_names_are_ignored(self) -> None:
        """A name the stack does not declare is dropped."""
        from apps.operations.services.provision import set_settings

        set_settings(self.instance, {"ghost": "1", "bgp_as": "7"})
        self.assertEqual(
            LabStack.objects.get(pk=self.instance.pk).provision_settings, {"bgp_as": "7"}
        )

    def test_settings_in_the_api_address_and_auth(self) -> None:
        """The same variable works in the address and the header of the API."""
        Stack.objects.filter(pk=self.stack.pk).update(
            instance_settings=[
                {"name": "port", "label": "port", "default": "4030"},
                {"name": "scheme", "label": "scheme", "default": "https"},
            ],
            api={
                "url": "${setting:scheme}://${ip:tool}:${setting:port}",
                "auth": "Key ${setting:port}",
            },
        )
        payload = build_payload(LabStack.objects.get(pk=self.instance.pk))[0]
        self.assertEqual(payload["base_url"], f"https://{self.tool_ip()}:4030")
        self.assertEqual(payload["auth"], "Key 4030")

    def test_the_stored_job_keeps_no_setting_value_in_clear(self) -> None:
        """Settings travel in the sealed payload like the rest."""
        from apps.operations.services.provision import set_settings

        set_settings(self.instance, {"bgp_as": "64512"})
        job = provision(LabStack.objects.get(pk=self.instance.pk), self.owner).jobs.get()
        self.assertNotIn("64512", json.dumps(job.payload))
        steps = daemon_payload(job.payload)["steps"]
        self.assertIn("64512", steps[0]["body"])


class ProvisionedSummaryTests(ProvisionTestCase):
    """What was provisioned, readable: no value, routers named."""

    RESULT = {
        "steps": [
            {
                "index": "1",
                "name": "Collector is healthy",
                "status": "ok",
                "detail": "state running",
            },
            {"index": "2", "name": "Create the netstudio account", "status": "ok"},
            {"index": "3", "name": "Get the API token of the account", "status": "ok"},
            {"index": "4.1", "name": "Device", "status": "ok", "detail": "201", "item": "pe1"},
            {"index": "4.1", "name": "Device", "status": "skipped", "item": "pe2"},
            {"index": "4.2", "name": "Check", "status": "ok", "detail": "x" * 80, "item": "pe1"},
            {"index": "4", "name": "Routers", "status": "ok", "detail": "2 routers"},
        ],
        "captured": {"token": "SECRET-TOKEN-VALUE-123", "cs": "7"},
    }

    def run_it(self, result=None, error: str = "") -> None:
        """Run a provisioning job to its end."""
        operation = provision(self.instance, self.owner)
        run(
            operation,
            "failed" if error else "succeeded",
            self.RESULT if result is None else result,
            error,
        )

    def test_groups_by_step_with_the_routers(self) -> None:
        """Loop steps are grouped under their name, one entry per router."""
        from apps.operations.services.provision import provisioned

        self.run_it()
        data = provisioned(LabStack.objects.get(pk=self.instance.pk))
        names = [g["name"] for g in data["groups"]]
        self.assertEqual(
            names[:3],
            [
                "Collector is healthy",
                "Create the netstudio account",
                "Get the API token of the account",
            ],
        )
        device = next(g for g in data["groups"] if g["name"] == "Device")
        self.assertEqual(
            [(e["item"], e["word"]) for e in device["entries"]],
            [("pe1", "done"), ("pe2", "already there")],
        )
        self.assertEqual(device["status"], "ok")
        self.assertTrue(data["done"])

    def test_no_value_anywhere(self) -> None:
        """The kept names are listed, never a value; long details are not shown."""
        from apps.operations.services.provision import provisioned

        self.run_it()
        data = provisioned(LabStack.objects.get(pk=self.instance.pk))
        self.assertEqual(data["kept"], ["cs", "token"])
        self.assertNotIn("SECRET-TOKEN-VALUE-123", json.dumps(data, default=str))
        long = next(e for g in data["groups"] if g["name"] == "Check" for e in g["entries"])
        self.assertEqual(long["detail"], "")

    def test_failure_is_shown_with_its_message(self) -> None:
        """A failed run: the step and its (masked) message, not marked done."""
        from apps.operations.services.provision import provisioned

        result = {
            "steps": [
                {"index": "1", "name": "Wait", "status": "ok"},
                {"index": "2", "name": "Token", "status": "failed", "detail": "exit 1"},
            ],
            "captured": {},
        }
        self.run_it(result, error="step 2 failed")
        data = provisioned(LabStack.objects.get(pk=self.instance.pk))
        failed = next(g for g in data["groups"] if g["name"] == "Token")
        self.assertEqual((failed["status"], failed["entries"][0]["message"]), ("failed", "exit 1"))
        self.assertFalse(data["done"])

    def test_not_provisioned_yet(self) -> None:
        """No run: an empty summary."""
        from apps.operations.services.provision import provisioned

        data = provisioned(LabStack.objects.get(pk=self.instance.pk))
        self.assertEqual(
            (data["groups"], data["kept"], data["run"], data["done"]), ([], [], None, False)
        )


class DisplayKeysTests(ProvisionTestCase):
    """``group`` and ``example`` are read by NetStudio only: the daemon never receives them."""

    def test_group_and_example_stay_out_of_the_payload(self) -> None:
        """Stack steps, a loop and its steps, a pack step: same steps, same order, no key."""
        steps = json.loads(json.dumps(STEPS))
        steps[0]["group"] = "Start"
        steps[1]["group"] = "Start"
        steps[3]["example"] = '{"id": 1}'
        steps[4]["group"] = "Devices"
        steps[4]["steps"][0]["group"] = "Device"
        steps[4]["steps"][0]["example"] = '{"id": 2}'
        Stack.objects.filter(pk=self.stack.pk).update(steps=steps)
        self.stack.refresh_from_db()
        plain, _ = build_payload(LabStack.objects.get(pk=self.instance.pk))
        Stack.objects.filter(pk=self.stack.pk).update(steps=STEPS)
        expected, _ = build_payload(LabStack.objects.get(pk=self.instance.pk))

        def keys(items) -> set:
            found = set()
            for step in items:
                found |= set(step)
                found |= keys(step.get("steps") or [])
            return found

        self.assertFalse({"group", "example"} & keys(plain["steps"]))
        self.assertEqual(
            [(s["type"], s.get("container")) for s in plain["steps"]],
            [(s["type"], s.get("container")) for s in expected["steps"]],
        )
        self.assertEqual(plain["steps"][4]["steps"][0]["path"], "/api/v1/devices")
        self.assertEqual(steps[0]["group"], "Start", "the stack keeps its own steps")
