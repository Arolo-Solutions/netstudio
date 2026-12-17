"""Apply now: the ``lab_redeploy`` operation and its ``waiting_user`` step.

Also the ``config.save`` result handler it relies on: versions stored, failed nodes.
"""

import base64
from datetime import timedelta
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.utils import timezone

from apps.catalog.models import Image
from apps.labs.models import Lab, LabShare, NodeConfig, PortForward
from apps.labs.services.forwards import NewForward, change_forwards
from apps.labs.tests.helpers import make_team, make_user
from apps.labs.tests.topology_data import SRL_IMAGE
from apps.operations.config_results import FAILED_OPTION
from apps.operations.models import Job, Operation
from apps.operations.services import (
    LabActionRefused,
    LabBusy,
    cancel_after_extraction,
    go_on_without_configs,
    pause_lab,
    redeploy_lab,
    restart_node,
    stop_lab,
)
from apps.operations.services.activity import operation_steps
from apps.operations.services.lost import LOST_AFTER, sweep_lost_operations
from apps.operations.services.redeploy import NOTIFIED_OPTION, recipients
from apps.operations.tasks import check_image_updates
from apps.operations.tests import test_labs, test_updates
from apps.operations.tests.test_labs import nodes_result, run_job
from apps.operations.tests.test_updates import NEW


def b64(text: str) -> str:
    """Return ``text`` in base64, as the daemon sends a configuration."""
    return base64.b64encode(text.encode()).decode()


def save_result(**configs: str | None) -> dict:
    """Return a ``config.save`` result: a node given None failed (``error``)."""
    return {
        "nodes": [
            {"name": name, "content": b64(text)}
            if text is not None
            else {"name": name, "error": "container exited"}
            for name, text in configs.items()
        ]
    }


class RedeployTestCase(test_labs.LabTestCase):
    """A running two-router lab with one pending rule added on spine1."""

    def setUp(self) -> None:
        """Start the lab, then add an SSH rule: pending."""
        super().setUp()
        self.run_start()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.spine = self.lab.nodes.get(name="spine1")
        change = change_forwards(self.lab, [NewForward(self.spine, 22)], user=self.user)
        self.rule = change.added[0]
        self.assertEqual(self.rule.status, PortForward.Status.PENDING_ADD)

    def answer(self, operation: Operation, **states: str) -> Operation:
        """Answer every job of ``operation`` not run yet, in order; return it reloaded."""
        for job in operation.jobs.filter(status=Job.Status.QUEUED).order_by("sequence"):
            result = nodes_result(self.lab, **states) if job.type.startswith("lab.") else {}
            if job.type == Job.Type.IMAGES_ENSURE:
                result = {"images": []}
            run_job(job, result)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        return operation

    def types(self, operation: Operation) -> list[str]:
        """Return the job types of ``operation`` in order."""
        return list(operation.jobs.order_by("sequence").values_list("type", flat=True))


class RedeployRefusedTests(RedeployTestCase):
    """Every blocking reason refuses the redeploy, nothing is created."""

    def assert_refused(self, text: str, **kwargs) -> None:
        """``redeploy_lab`` raises with ``text`` and creates no operation."""
        count = Operation.objects.count()
        with self.assertRaisesMessage(LabActionRefused, text):
            redeploy_lab(self.lab, self.user, **kwargs)
        self.assertEqual(Operation.objects.count(), count)

    def test_no_pending_change(self) -> None:
        """Nothing to apply."""
        self.rule.delete()
        self.assert_refused("has no pending port forward change")

    def test_stopped_lab(self) -> None:
        """A stopped lab applies its rules at the next start."""
        self.answer(stop_lab(self.lab, self.user))
        self.assertEqual(self.lab.state, Lab.State.STOPPED)
        self.assert_refused("is stopped: cannot apply")

    def test_busy(self) -> None:
        """Another operation runs: ``LabBusy``."""
        restart_node(self.lab, self.spine, self.user)
        with self.assertRaises(LabBusy):
            redeploy_lab(self.lab, self.user)

    def test_host_offline(self) -> None:
        """The host must be online."""
        self.host.maintenance = True
        self.host.save()
        self.host.refresh_status()
        self.assert_refused("is maintenance: cannot apply the changes")

    def test_invalid_topology(self) -> None:
        """A topology with errors is not deployed."""
        self.spine.image_reference = "unknown.example.net/missing/image:1"
        self.spine.save()
        self.assert_refused("The topology of dc-fabric has errors")

    def test_read_access(self) -> None:
        """Write access is needed."""
        reader = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        with self.assertRaises(PermissionDenied):
            redeploy_lab(self.lab, reader)


class RedeployTests(RedeployTestCase):
    """Extraction, destroy, start: one operation."""

    def test_extraction_then_destroy_and_start(self) -> None:
        """Every node extracted: destroy and start jobs created, the rule is deployed."""
        operation = redeploy_lab(self.lab, self.user)
        self.assertEqual(operation.kind, Operation.Kind.LAB_REDEPLOY)
        self.assertEqual(self.types(operation), [Job.Type.CONFIG_SAVE])
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertTrue(operation.options[Operation.MORE_JOBS_OPTION])
        labels = [step.label for step in operation_steps(operation)]
        self.assertEqual(
            labels, ["Checks", "Extract configurations", "Stop lab", "Deploy", "Inspect"]
        )

        save = operation.jobs.get()
        run_job(save, save_result(leaf1="hostname leaf1\n", spine1="hostname spine1\n"))
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.RUNNING)
        self.assertNotIn(Operation.MORE_JOBS_OPTION, operation.options)
        self.assertEqual(
            self.types(operation),
            [
                Job.Type.CONFIG_SAVE,
                Job.Type.LAB_DESTROY,
                Job.Type.IMAGES_ENSURE,
                Job.Type.LAB_DEPLOY,
                Job.Type.LAB_INSPECT,
            ],
        )
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        self.assertEqual(operation.options["forwards"], [self.rule.pk])
        spine_config = NodeConfig.objects.get(node=self.spine)
        self.assertEqual(
            (spine_config.version, spine_config.origin, spine_config.content),
            (1, NodeConfig.Origin.STOP, "hostname spine1\n"),
        )

        destroy = operation.jobs.get(type=Job.Type.LAB_DESTROY)
        run_job(destroy, {"ok": True, "leftovers": []})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DEPLOYING)
        deploy = operation.jobs.get(type=Job.Type.LAB_DEPLOY)
        self.assertIn("- 20000:22/tcp", deploy.payload["yaml"])
        self.assertIn("hostname spine1\n", test_labs.files_of(deploy.payload).values())

        operation = self.answer(operation)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED, operation.log)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.status, PortForward.Status.DEPLOYED)
        self.assertIn("Port forwards applied: 1 added, 0 removed.", operation.log)

    def test_extraction_failure_waits_for_the_user(self) -> None:
        """A failed node: ``waiting_user``, nothing destroyed, the queue holds."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), save_result(leaf1=None, spine1="hostname spine1\n"))
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.WAITING_USER)
        self.assertEqual(operation.options[FAILED_OPTION], {"leaf1": "container exited"})
        self.assertEqual(self.types(operation), [Job.Type.CONFIG_SAVE])
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertIn("Extraction failed for leaf1: container exited", operation.log)
        self.assertEqual(NodeConfig.objects.filter(node=self.spine).count(), 1)
        steps = operation_steps(operation)
        self.assertEqual([step.state for step in steps][-3:], ["pending"] * 3)
        with self.assertRaises(LabBusy):
            redeploy_lab(self.lab, self.user)

        operation = go_on_without_configs(self.lab, self.user)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.RUNNING)
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        self.assertIn("alice goes on without the configurations of leaf1.", operation.log)
        operation = self.answer(operation)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED, operation.log)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.status, PortForward.Status.DEPLOYED)

    def test_cancel_after_failure(self) -> None:
        """Cancel: the operation is cancelled, the lab keeps running, the rule stays pending."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), save_result(leaf1=None, spine1=None))
        operation = cancel_after_extraction(self.lab, self.user)
        self.lab.refresh_from_db()
        self.rule.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.CANCELLED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertEqual(self.rule.status, PortForward.Status.PENDING_ADD)
        self.assertEqual(operation.jobs.count(), 1)
        with self.assertRaisesMessage(LabActionRefused, "No operation of dc-fabric waits"):
            go_on_without_configs(self.lab, self.user)

    def test_answer_needs_write_access(self) -> None:
        """Go on and cancel need write access."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), save_result(leaf1=None, spine1=None))
        reader = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        with self.assertRaises(PermissionDenied):
            go_on_without_configs(self.lab, reader)
        with self.assertRaises(PermissionDenied):
            cancel_after_extraction(self.lab, reader)

    def test_node_not_reported_counts_as_failed(self) -> None:
        """A node missing from the result, or not valid base64, failed."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), {"nodes": [{"name": "spine1", "content": "%%%"}]})
        operation.refresh_from_db()
        self.assertEqual(
            operation.options[FAILED_OPTION],
            {
                "leaf1": "not reported by the daemon",
                "spine1": "the configuration is not valid base64",
            },
        )

    def test_without_extraction(self) -> None:
        """Extraction unchecked: every job at once, the lab is stopping."""
        operation = redeploy_lab(self.lab, self.user, extract_configs=False)
        self.lab.refresh_from_db()
        self.assertEqual(self.types(operation)[0], Job.Type.LAB_DESTROY)
        self.assertNotIn(Job.Type.CONFIG_SAVE, self.types(operation))
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        self.assertFalse(operation.options["extract_configs"])
        operation = self.answer(operation)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED, operation.log)

    def test_paused_lab_is_not_extracted(self) -> None:
        """A paused lab: no extraction (its nodes are stopped), destroy then start."""
        self.answer(pause_lab(self.lab, self.user))
        self.assertEqual(self.lab.state, Lab.State.PAUSED)
        operation = redeploy_lab(self.lab, self.user)
        self.assertEqual(self.types(operation)[0], Job.Type.LAB_DESTROY)
        operation = self.answer(operation)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_failed_start_part_leaves_the_lab_failed(self) -> None:
        """The deploy fails: the lab is failed, the rule stays as written (no rollback)."""
        operation = redeploy_lab(self.lab, self.user, extract_configs=False)
        for job in operation.jobs.order_by("sequence"):
            if job.type == Job.Type.LAB_DEPLOY:
                run_job(job, error="host port already in use")
                break
            run_job(job, {"images": []} if job.type == Job.Type.IMAGES_ENSURE else {})
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.rule.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertEqual(self.lab.state, Lab.State.FAILED)
        self.assertEqual(self.rule.status, PortForward.Status.PENDING_ADD)

    def test_failed_extraction_job_keeps_the_lab(self) -> None:
        """The whole ``config.save`` fails: nothing destroyed, the user is asked."""
        operation = redeploy_lab(self.lab, self.user)
        run_job(operation.jobs.get(), error="lab not found")
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.WAITING_USER)
        self.assertEqual(
            operation.options["extract_failed"],
            {"leaf1": "lab not found", "spine1": "lab not found"},
        )
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_waiting_extraction_is_left_alone_by_the_lost_task_sweep(self) -> None:
        """Apply now whose ``config.save`` job is still queued: the job expiry deals with it."""
        operation = redeploy_lab(self.lab, self.user, extract_configs=True)
        self.assertTrue(operation.jobs.exists())
        self.assertEqual(sweep_lost_operations(timezone.now() + LOST_AFTER * 2), [])


class NotificationTests(RedeployTestCase):
    """People the lab is shared with are notified when the redeploy starts."""

    def test_shares_notified(self) -> None:
        """Shared users, team members and the owner, not the one who asked."""
        bob = make_user("bob")
        carol = make_user("carol")
        writer = make_user("dave")
        make_user("eve")
        team = make_team("Network team", carol, bob)
        LabShare.objects.create(lab=self.lab, user=bob, access=LabShare.Access.READ)
        LabShare.objects.create(lab=self.lab, team=team, access=LabShare.Access.READ)
        LabShare.objects.create(lab=self.lab, user=writer, access=LabShare.Access.WRITE)
        self.assertEqual(
            [user.username for user in recipients(self.lab, writer)], ["alice", "bob", "carol"]
        )
        operation = redeploy_lab(self.lab, writer)
        self.assertEqual(
            sorted(operation.options[NOTIFIED_OPTION]), sorted([self.user.pk, bob.pk, carol.pk])
        )
        operation.refresh_from_db()
        self.assertIn("Notified: alice, bob, carol.", operation.log)

    def test_everyone_notified(self) -> None:
        """A lab shared with everyone notifies every active user with a role."""
        bob = make_user("bob")
        make_user("nobody", None)
        idle = make_user("idle")
        idle.is_active = False
        idle.save(update_fields=["is_active"])
        self.lab.everyone_access = LabShare.Access.READ
        self.assertEqual([user.username for user in recipients(self.lab, bob)], ["alice"])
        self.assertEqual([user.username for user in recipients(self.lab, self.user)], ["bob"])

    def test_not_shared(self) -> None:
        """A lab nobody else works on: no one is notified."""
        operation = redeploy_lab(self.lab, self.user)
        self.assertEqual(operation.options[NOTIFIED_OPTION], [])
        operation.refresh_from_db()
        self.assertNotIn("Notified", operation.log)


class RedeployUpdatesTests(test_updates.UpdatesTestCase):
    """With "Update images at start" on, the new versions are pulled before the destroy."""

    def queue_redeploy(self) -> Operation:
        """Run the lab, add a pending rule, turn the setting on and queue Apply now."""
        self.image.registry = None
        self.image.save()
        self.run_start()
        self.image.registry = self.registry
        self.image.save()
        spine = self.lab.nodes.get(name="spine1")
        change_forwards(self.lab, [NewForward(spine, 22)], user=self.user)
        self.lab.update_images_at_start = True
        self.lab.save()
        with (
            mock.patch("apps.operations.tasks.check_image_updates.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            operation = redeploy_lab(self.lab, self.user, extract_configs=False)
        delay.assert_called_once_with(operation.pk)
        return operation

    def test_lost_task_fails_apply_now_and_keeps_the_lab(self) -> None:
        """No task ran: past the bound Apply now fails, the lab runs on, Apply now works again."""
        operation = self.queue_redeploy()
        late = timezone.now() + LOST_AFTER + timedelta(minutes=1)
        self.assertEqual(sweep_lost_operations(late), [operation.pk])
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("Nothing was stopped", operation.summary)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        self.assertFalse(operation.jobs.exists())
        # A late task changes nothing; a new Apply now is accepted.
        with self.registry_gives(NEW), self.env(digest=NEW, config="v2"):
            check_image_updates(operation.pk)
        self.assertFalse(operation.jobs.exists())
        self.assertEqual(self.calls(), [])
        with mock.patch("apps.operations.tasks.check_image_updates.delay"):
            redeploy_lab(self.lab, self.user, extract_configs=False)

    def test_an_error_in_the_task_fails_apply_now(self) -> None:
        """The service raises: Apply now fails at once, nothing destroyed."""
        operation = self.queue_redeploy()
        with mock.patch(
            "apps.operations.services.updates.apply_start_updates", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(check_image_updates(operation.pk), Operation.Status.FAILED)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)

    def test_setting_on_pulls_before_destroy(self) -> None:
        """No extraction: the Celery task pulls, then creates the destroy and start jobs."""
        operation = self.queue_redeploy()
        self.assertEqual(operation.jobs.count(), 0)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.RUNNING)
        labels = [step.label for step in operation_steps(operation)]
        self.assertEqual(labels, ["Checks", "Stop lab", "Deploy", "Inspect"])

        with self.registry_gives(NEW), self.env(digest=NEW, config="v2"):
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertIn("pulling (lab setting)", operation.log)
        self.assertNotEqual(Image.objects.live().get(reference=SRL_IMAGE).pk, self.image.pk)
        self.assertEqual(operation.jobs.first().type, Job.Type.LAB_DESTROY)
        self.assertEqual(self.lab.state, Lab.State.STOPPING)
        labels = [step.label for step in operation_steps(operation)]
        self.assertEqual(labels[:3], ["Checks", "Image updates", "Stop lab"])
