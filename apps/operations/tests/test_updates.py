"""Image updates at lab start: services, task and dialog.

The registry is an ``httpx.MockTransport`` that gives a fake newer digest for the tag (no
test reaches the network); pulls run with the fake skopeo on ``PATH``. The Celery task is
called directly.
"""

from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.images.services import pull
from apps.catalog.images.services import registry as client
from apps.catalog.images.services.reference import PullTarget
from apps.catalog.models import Image, Registry
from apps.catalog.tests.images.test_pull import FakeSkopeoMixin
from apps.catalog.tests.images.test_update import NEW, OLD, manifest_registry
from apps.hosts.models import HostImage
from apps.labs.models import Lab, LabShare
from apps.labs.services import forwards
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_lab, make_user
from apps.labs.tests.topology_data import SRL_IMAGE, two_routers
from apps.operations.models import Job, Operation
from apps.operations.services import (
    continue_start,
    force_stop_lab,
    start_lab,
    start_updates,
    stop_lab,
)
from apps.operations.services.labs import LabActionRefused
from apps.operations.services.lost import LOST_AFTER, sweep_lost_operations
from apps.operations.services.updates import (
    PROGRESS_STEP_BYTES,
    PULL_ALL,
    pull_progress_logger,
    update_choice,
)
from apps.operations.tasks import check_image_updates
from apps.operations.tests.test_labs import LabTestCase, job_of, run_job

HTMX = {"HTTP_HX_REQUEST": "true"}
#: Repository path and tag of the router image of ``two_routers`` in its registry.
SRL_TAG = "nokia/srlinux:25.7.1"


class UpdatesTestCase(FakeSkopeoMixin, LabTestCase):
    """The router image of the lab comes from a registry; the registry has a newer version."""

    def setUp(self) -> None:
        """Attach the router image to ``ghcr.io``, pulled with the digest ``OLD``."""
        super().setUp()
        Registry.objects.filter(url="ghcr.io").update(name="GitHub")
        self.registry = Registry.objects.get(url="ghcr.io")
        self.image = Image.objects.get(reference=SRL_IMAGE)
        self.image.registry = self.registry
        self.image.manifest_digest = OLD
        self.image.save()

    def registry_gives(self, digest: str | None = NEW):
        """Answer the manifest of the router image with ``digest`` (None: 404)."""
        digests = {SRL_TAG: digest} if digest else {}
        return mock.patch.object(client, "TRANSPORT", manifest_registry(digests))

    def unreachable(self):
        """A registry that does not answer."""

        def handler(request):
            raise client.httpx.ConnectError("refused", request=request)

        return mock.patch.object(client, "TRANSPORT", client.httpx.MockTransport(handler))

    def start_queued(self, **kwargs) -> Operation:
        """Start the lab, check that the update check was queued, return the operation."""
        with (
            mock.patch("apps.operations.tasks.check_image_updates.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            operation = start_lab(self.lab, self.user, **kwargs)
        delay.assert_called_once_with(operation.pk)
        return operation

    def run_task(self, operation: Operation, digest: str | None = NEW) -> Operation:
        """Run the Celery task with the registry giving ``digest`` and the fake skopeo."""
        with self.registry_gives(digest), self.env(digest=NEW, config="v2"):
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        return operation

    def images_payload_ids(self, operation: Operation) -> list[int]:
        """Return the image ids of the ``images.ensure`` job of ``operation``."""
        payload = job_of(operation, Job.Type.IMAGES_ENSURE).payload
        return [entry["id"] for entry in payload["images"]]


class ChoiceTests(UpdatesTestCase):
    """What the start pulls: the dialog choice, else the lab setting."""

    def test_setting_off(self) -> None:
        """No choice and the setting off: nothing is pulled."""
        self.assertEqual(update_choice(self.lab, None), [])

    def test_setting_on(self) -> None:
        """No choice and the setting on: every new version is pulled."""
        self.lab.update_images_at_start = True
        self.assertEqual(update_choice(self.lab, None), PULL_ALL)

    def test_dialog_choice(self) -> None:
        """References ticked in the dialog, sorted, once each."""
        self.assertEqual(update_choice(self.lab, ["b", "a", "b"]), ["a", "b"])


class StartUpdatesTests(UpdatesTestCase):
    """``start_updates``: what the start dialog lists, checked when it opens."""

    def test_newer_version_listed(self) -> None:
        """The router image is listed with the nodes that use it and the other labs."""
        other = make_lab(self.user, self.host, name="other")
        save_topology(other, two_routers(), self.user, None)
        with self.registry_gives(NEW):
            result = start_updates(self.lab)
        self.assertEqual(result.references, [SRL_IMAGE])
        update = result.updates[0]
        self.assertEqual(update.nodes, ["leaf1", "spine1"])
        self.assertEqual(update.other_labs, 1)
        self.assertEqual(update.image.remote_digest, NEW)
        self.assertEqual(result.failures, [])

    def test_up_to_date(self) -> None:
        """Same digest in the registry: nothing to list."""
        with self.registry_gives(OLD):
            result = start_updates(self.lab)
        self.assertEqual(result.updates, [])
        self.image.refresh_from_db()
        self.assertFalse(self.image.update_available)

    def test_registry_unreachable(self) -> None:
        """A registry that does not answer is listed as a failure, with the reason."""
        with self.unreachable():
            result = start_updates(self.lab)
        self.assertEqual(result.updates, [])
        self.assertEqual(len(result.failures), 1)
        self.assertIn("Cannot connect to GitHub", result.failures[0].message)

    def test_uploads_never_concerned(self) -> None:
        """An uploaded image is never checked."""
        Image.objects.filter(pk=self.image.pk).update(source=Image.Source.UPLOAD, registry=None)
        with self.registry_gives(NEW):
            self.assertEqual(start_updates(self.lab).updates, [])


class StartLabTests(UpdatesTestCase):
    """``start_lab`` with registry images: the jobs wait for the update check."""

    def test_jobs_wait_for_the_check(self) -> None:
        """No job at once; the choice is stored; the task is queued after the commit."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        self.assertFalse(operation.jobs.exists())
        self.assertEqual(operation.options["update_images"], [SRL_IMAGE])
        self.assertFalse(operation.options["destroy_first"])
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.DEPLOYING)

    def test_without_registry_image_jobs_at_once(self) -> None:
        """A lab without registry image gets its jobs at once, as before (no task)."""
        Image.objects.filter(pk=self.image.pk).update(registry=None)
        with (
            mock.patch("apps.operations.tasks.check_image_updates.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            operation = start_lab(self.lab, self.user)
        delay.assert_not_called()
        self.assertEqual(
            list(operation.jobs.values_list("type", flat=True)),
            [Job.Type.IMAGES_ENSURE, Job.Type.LAB_DEPLOY, Job.Type.LAB_INSPECT],
        )


class ContinueStartTests(UpdatesTestCase):
    """The Celery task: check, pull the chosen updates, then create the jobs."""

    def test_chosen_update_pulled_then_jobs(self) -> None:
        """Fake newer digest, update chosen: the new copy is pulled and sent to the host."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        operation = self.run_task(operation)
        live = Image.objects.live().get(reference=SRL_IMAGE)
        self.assertNotEqual(live.pk, self.image.pk)
        self.assertEqual(live.manifest_digest, NEW)
        self.image.refresh_from_db()
        self.assertEqual(self.image.superseded_by, live)
        self.assertEqual(
            list(operation.jobs.values_list("type", flat=True)),
            [Job.Type.IMAGES_ENSURE, Job.Type.LAB_DEPLOY, Job.Type.LAB_INSPECT],
        )
        self.assertIn(live.pk, self.images_payload_ids(operation))
        self.assertNotIn(self.image.pk, self.images_payload_ids(operation))
        self.assertIn(
            f"updates: {SRL_IMAGE} has a newer version, pulling (option chosen at start)",
            operation.log,
        )
        self.assertIn(f"updates: {SRL_IMAGE} updated in the library (", operation.log)
        self.assertEqual(operation.status, Operation.Status.QUEUED)

    def test_pull_progress_in_the_start_log(self) -> None:
        """The start log follows the pull like a transfer: quarters of the library copy."""
        Image.objects.filter(pk=self.image.pk).update(size_bytes=400_000)
        operation = self.start_queued(update_images=[SRL_IMAGE])
        with (
            self.registry_gives(NEW),
            self.env(digest=NEW, config="v2", blob_bytes="300000", delay="0.4"),
            mock.patch.object(pull, "PROGRESS_INTERVAL", 0.05),
        ):
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        self.assertIn(f"updates: {SRL_IMAGE}: 75% pulled (", operation.log)
        self.assertIn("of about 390.6\xa0KB)", operation.log)
        self.assertLess(
            operation.log.index("75% pulled"), operation.log.index("updated in the library")
        )

    def test_pull_progress_logger_without_library_size(self) -> None:
        """Without the size of a library copy, a line every PROGRESS_STEP_BYTES."""
        lines = []
        on_progress = pull_progress_logger("nginx:latest", lines.append)
        for done in (
            100,
            PROGRESS_STEP_BYTES + 1,
            PROGRESS_STEP_BYTES + 2,
            2 * PROGRESS_STEP_BYTES,
        ):
            on_progress(done, 0)
        self.assertEqual(
            lines,
            [
                "updates: nginx:latest: 256.0\xa0MB pulled so far",
                "updates: nginx:latest: 512.0\xa0MB pulled so far",
            ],
        )

    def test_setting_on_pulls(self) -> None:
        """The lab setting on, no dialog: the start pulls the new version on its own."""
        self.lab.update_images_at_start = True
        self.lab.save()
        operation = self.start_queued()
        self.assertEqual(operation.options["update_images"], PULL_ALL)
        operation = self.run_task(operation)
        self.assertIn("pulling (lab setting)", operation.log)
        self.assertNotEqual(Image.objects.live().get(reference=SRL_IMAGE).pk, self.image.pk)

    def test_not_chosen_keeps_the_library_copy(self) -> None:
        """Update not chosen: logged, nothing pulled, the library copy goes to the host."""
        operation = self.run_task(self.start_queued(update_images=[]))
        self.assertEqual(Image.objects.live().get(reference=SRL_IMAGE).pk, self.image.pk)
        self.assertEqual(self.calls(), [])
        self.assertIn(
            f"updates: {SRL_IMAGE} has a newer version on GitHub, kept the library copy",
            operation.log,
        )
        self.assertIn(self.image.pk, self.images_payload_ids(operation))

    def test_up_to_date(self) -> None:
        """Same digest in the registry: logged as up to date, nothing pulled."""
        operation = self.run_task(self.start_queued(update_images=[SRL_IMAGE]), digest=OLD)
        self.assertIn(f"updates: {SRL_IMAGE} is up to date", operation.log)
        self.assertEqual(self.calls(), [])
        self.assertEqual(operation.jobs.count(), 3)

    def test_registry_unreachable_is_not_a_failure(self) -> None:
        """The registry does not answer: logged, the start goes on with the library copy."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        with self.unreachable():
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        self.assertIn(
            f"updates: cannot check {SRL_IMAGE} on GitHub (Cannot connect to GitHub.)",
            operation.log,
        )
        self.assertEqual(operation.status, Operation.Status.QUEUED)
        self.assertEqual(operation.jobs.count(), 3)

    def test_failed_pull_is_not_a_failure(self) -> None:
        """A pull that fails is logged; the start goes on with the library copy."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        with self.registry_gives(NEW), self.env(fail="manifest unknown"):
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        self.assertIn(f"updates: {SRL_IMAGE} pull failed (", operation.log)
        self.assertIn("kept the library copy", operation.log)
        self.assertEqual(Image.objects.live().get(reference=SRL_IMAGE, status="ready"), self.image)
        self.assertIn(self.image.pk, self.images_payload_ids(operation))

    def test_failed_lab_destroys_first(self) -> None:
        """A start of a failed lab keeps ``lab.destroy`` first once the jobs are created."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.FAILED)
        self.lab.refresh_from_db()
        operation = self.run_task(self.start_queued(update_images=[]))
        self.assertEqual(
            list(operation.jobs.values_list("type", flat=True)),
            [
                Job.Type.LAB_DESTROY,
                Job.Type.IMAGES_ENSURE,
                Job.Type.LAB_DEPLOY,
                Job.Type.LAB_INSPECT,
            ],
        )

    def test_force_stop_before_the_task(self) -> None:
        """A force stop cancels the start: the task creates no job."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        self.lab.refresh_from_db()
        force_stop_lab(self.lab, self.user)
        operation = self.run_task(operation)
        self.assertEqual(operation.status, Operation.Status.CANCELLED)
        self.assertFalse(operation.jobs.exists())
        self.assertEqual(self.calls(), [])

    def test_run_twice(self) -> None:
        """A second run of the task adds nothing."""
        operation = self.run_task(self.start_queued(update_images=[]))
        self.assertIsNotNone(continue_start(operation.pk))
        self.assertEqual(operation.jobs.count(), 3)

    def test_forwards_published_when_the_jobs_are_created(self) -> None:
        """A rule added during the image check is in the ``lab.deploy`` the task builds."""
        operation = self.start_queued(update_images=[])
        self.assertNotIn(forwards.PUBLISHED_OPTION, operation.options)
        self.lab.refresh_from_db()
        spine = self.lab.nodes.get(name="spine1")
        rule = forwards.change_forwards(
            self.lab, adds=[forwards.NewForward(node=spine, node_port=22)], user=self.user
        ).added[0]
        operation = self.run_task(operation)
        self.assertEqual(operation.options[forwards.PUBLISHED_OPTION], [rule.pk])
        self.assertEqual(operation.options["update_images"], [])

    def test_jobs_run_to_the_end(self) -> None:
        """Once created, the jobs run like any start: the lab ends running."""
        operation = self.run_task(self.start_queued(update_images=[SRL_IMAGE]))
        for job in operation.jobs.order_by("sequence"):
            result = {"images": []} if job.type == Job.Type.IMAGES_ENSURE else {}
            if job.type in (Job.Type.LAB_DEPLOY, Job.Type.LAB_INSPECT):
                result = {
                    "nodes": [
                        {"name": name, "state": "running", "container_id": f"c-{name}"}
                        for name in ("leaf1", "spine1")
                    ],
                    "volumes": [],
                }
            run_job(job, result)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED, operation.log)
        self.assertEqual(self.lab.state, Lab.State.RUNNING)


class LostStartTaskTests(UpdatesTestCase):
    """The task of a start is lost or raises: the start fails, the lab can start again."""

    def test_lost_task_fails_the_start_past_the_bound(self) -> None:
        """No task ran: kept until the bound, then failed with a reason, the lab ``failed``."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        now = timezone.now()
        self.assertEqual(sweep_lost_operations(now + LOST_AFTER - timedelta(minutes=1)), [])
        late = now + LOST_AFTER + timedelta(minutes=1)
        self.assertEqual(sweep_lost_operations(late), [operation.pk])
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("did not finish", operation.summary)
        self.assertEqual(self.lab.state, Lab.State.FAILED)
        # The lab can start again.
        self.start_queued(update_images=[])

    def test_late_task_after_the_sweep_does_nothing(self) -> None:
        """The task arrives after the sweep: no pull, no job, the operation stays failed."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        sweep_lost_operations(timezone.now() + LOST_AFTER + timedelta(minutes=1))
        operation = self.run_task(operation)
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertFalse(operation.jobs.exists())
        self.assertEqual(self.calls(), [])

    def test_a_start_with_its_jobs_is_left_alone(self) -> None:
        """Jobs created: the job expiry deals with them, not this sweep."""
        operation = self.run_task(self.start_queued(update_images=[]))
        self.assertEqual(sweep_lost_operations(timezone.now() + LOST_AFTER * 2), [])
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.QUEUED)

    def test_an_error_in_the_task_fails_the_start(self) -> None:
        """The service raises: the operation fails at once instead of holding the lab."""
        operation = self.start_queued(update_images=[SRL_IMAGE])
        with mock.patch(
            "apps.operations.services.labs.apply_start_updates", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(check_image_updates(operation.pk), Operation.Status.FAILED)
        operation.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("Unexpected error", operation.summary)
        self.assertEqual(self.lab.state, Lab.State.FAILED)


@override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.com/")
class StartDialogTests(UpdatesTestCase):
    """``GET`` and ``POST /labs/<id>/start``."""

    def setUp(self) -> None:
        """Signed in as the owner."""
        super().setUp()
        self.client.force_login(self.user)
        self.url = reverse("labs:start", args=[self.lab.pk])

    def test_dialog_lists_the_update(self) -> None:
        """The dialog lists the image, unchecked, with the switch off and the setting link."""
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "1 image has a newer version in its registry")
        self.assertContains(response, "Pull the new versions before starting")
        self.assertContains(response, f'value="{SRL_IMAGE}"')
        self.assertContains(response, "To skip this question")
        self.assertContains(response, "leaf1, spine1")

    def test_dialog_with_the_setting_on(self) -> None:
        """Setting on: the dialog says the images are pulled and asks nothing."""
        self.lab.update_images_at_start = True
        self.lab.save()
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertContains(response, "The new versions are pulled before starting")
        self.assertNotContains(response, 'name="pull_updates"')
        self.assertNotContains(response, 'name="update"')

    def test_dialog_without_update(self) -> None:
        """Nothing newer: no update panel."""
        with self.registry_gives(OLD):
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-updates")

    def test_dialog_registry_unreachable(self) -> None:
        """A registry that does not answer is named; the start uses the library copy."""
        with self.unreachable():
            response = self.client.get(self.url, **HTMX)
        self.assertContains(response, "1 image could not be checked")
        self.assertContains(response, "The start uses the copy in the library.")

    def test_dialog_names_the_images_to_transfer(self) -> None:
        """An image the host does not hold yet is named with its size; once there, it is not."""
        Image.objects.filter(pk=self.image.pk).update(size_bytes=2_600_000_000)
        HostImage.objects.filter(image=self.image).delete()
        # Its archive is in the image store: the start can send it.
        archive = mock.patch("apps.operations.services.labs.archive_file", return_value="x.tar")
        view_archive = mock.patch("apps.labs.views.start.archive_file", return_value="x.tar")
        with self.registry_gives(OLD), archive, view_archive:
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-unsendable")
        self.assertContains(response, 'id="start-transfers"')
        self.assertContains(response, "1 image will be transferred")
        self.assertContains(
            response, f"<code>{SRL_IMAGE}</code> (2.4\xa0GB) is not on {self.lab.host.name} yet."
        )
        HostImage.objects.create(host=self.lab.host, image=self.image, present=True)
        with self.registry_gives(OLD):
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-transfers")

    def test_dialog_names_an_image_it_cannot_transfer(self) -> None:
        """No archive but a newer version: not "will be transferred", pull it or refused (B2-18).

        With "Update images at start" on, the start pulls it first: then it is a transfer.
        """
        Image.objects.filter(pk=self.image.pk).update(update_available=True)
        HostImage.objects.filter(image=self.image).delete()
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-blocker")
        self.assertNotContains(response, "will be transferred")
        self.assertContains(response, 'id="start-unsendable"')
        self.assertContains(response, "1 image cannot be transferred")
        self.assertContains(
            response,
            f"<code>{SRL_IMAGE}</code> is not on {self.lab.host.name} and the library has no"
            " archive of it to send.",
        )
        self.lab.update_images_at_start = True
        self.lab.save()
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-unsendable")
        self.assertContains(response, "1 image will be transferred")

    def test_dialog_does_not_promise_an_image_it_cannot_pull(self) -> None:
        """Setting on, no archive, a newer version known from the last check, but the check of
        the dialog finds none (or the registry does not answer): the start cannot pull it, so
        it is not "will be transferred" but named as an image the start cannot send."""
        self.lab.update_images_at_start = True
        self.lab.save()
        HostImage.objects.filter(image=self.image).delete()
        cases = (
            ("no newer", self.registry_gives(OLD), "no newer version could be pulled from its"),
            ("down", self.unreachable(), "its registry could not be checked: "),
        )
        for case, registry, why in cases:
            with self.subTest(case=case):
                Image.objects.filter(pk=self.image.pk).update(update_available=True)
                with registry:
                    response = self.client.get(self.url, **HTMX)
                self.assertNotContains(response, "start-blocker")
                self.assertNotContains(response, "will be transferred")
                self.assertNotContains(response, "start-unsendable")
                self.assertContains(response, 'id="start-unpullable"')
                self.assertContains(
                    response,
                    f"<code>{SRL_IMAGE}</code> is not on {self.lab.host.name}, the library has"
                    f" no archive of it to send, and {why}",
                )
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-unpullable")
        self.assertContains(response, "1 image will be transferred")

    def test_start_disabled_when_the_start_would_be_refused(self) -> None:
        """An image the start cannot send: Start disabled with the reason next to it, not
        after the click; a ticked box enables it back when the pull makes the start possible.
        """
        HostImage.objects.filter(image=self.image).delete()
        Image.objects.filter(pk=self.image.pk).update(update_available=True)
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertContains(response, 'id="start-unsendable"')
        self.assertContains(response, 'id="start-submit" type="submit" disabled>')
        self.assertContains(
            response,
            "Tick the image that cannot be transferred under &quot;Pull the new versions before"
            " starting&quot; to start.",
        )
        # A change of the boxes asks the server for the footer, naming the image to tick.
        self.assertContains(response, f'hx-post="{self.url}/check"')
        self.assertContains(response, f'<input type="hidden" name="needed" value="{SRL_IMAGE}">')
        check = f"{self.url}/check"
        unticked = self.client.post(check, {"needed": SRL_IMAGE, "pull_updates": "on"}, **HTMX)
        self.assertContains(unticked, 'id="start-submit" type="submit" disabled>')
        self.assertContains(unticked, 'id="start-refused"')
        ticked = self.client.post(
            check, {"needed": SRL_IMAGE, "pull_updates": "on", "update": SRL_IMAGE}, **HTMX
        )
        self.assertContains(ticked, 'id="start-submit" type="submit">')
        self.assertNotContains(ticked, "start-refused")
        # The switch off unticks every box: refused again.
        off = self.client.post(check, {"needed": SRL_IMAGE, "update": SRL_IMAGE}, **HTMX)
        self.assertContains(off, 'id="start-submit" type="submit" disabled>')
        # The server keeps its refusal when the box is not ticked.
        response = self.client.post(self.url, {}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(
            Operation.objects.filter(lab=self.lab, kind=Operation.Kind.LAB_START).exists()
        )

        # No newer version to pull: nothing the dialog can tick enables Start.
        self.lab.update_images_at_start = True
        self.lab.save()
        Image.objects.filter(pk=self.image.pk).update(update_available=True)
        with self.registry_gives(OLD):
            response = self.client.get(self.url, **HTMX)
        self.assertContains(response, 'id="start-unpullable"')
        self.assertContains(response, 'id="start-submit" type="submit" disabled>')
        self.assertContains(response, "1 image cannot be transferred: the lab cannot start.")
        self.assertNotContains(response, "/check")

    def test_start_enabled_when_every_image_can_be_sent(self) -> None:
        """Nothing blocks the start: Start enabled, no reason next to it."""
        with self.registry_gives(NEW):
            response = self.client.get(self.url, **HTMX)
        self.assertContains(response, 'id="start-submit" type="submit">')
        self.assertNotContains(response, "start-refused")
        self.assertNotContains(response, 'name="needed"')

    def test_dialog_failed_check_of_an_image_without_archive(self) -> None:
        """No archive and a registry that does not answer: the dialog says only that the
        start cannot send it, why and what to do, not that it uses the library copy.
        Another image whose check failed but that the host holds keeps that sentence.
        """
        HostImage.objects.filter(image=self.image).delete()
        Image.objects.filter(pk=self.image.pk).update(update_available=True)
        with self.unreachable():
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-check-failures")
        self.assertNotContains(response, "The start uses the copy in the library")
        self.assertContains(response, 'id="start-unpullable"')
        self.assertContains(
            response,
            f"<code>{SRL_IMAGE}</code> is not on {self.lab.host.name}, the library has no"
            " archive of it to send, and its registry could not be checked: ",
        )
        self.assertContains(response, "The start cannot send it: ask an administrator to pull")
        self.client.force_login(make_user("ada", Role.ADMINISTRATOR))
        with self.unreachable():
            response = self.client.get(self.url, **HTMX)
        self.assertContains(response, "The start cannot send it: pull it again from the")
        self.client.force_login(self.user)

        # Held by the host: its failed check is named with the library copy.
        HostImage.objects.create(host=self.lab.host, image=self.image, present=True)
        with self.unreachable():
            response = self.client.get(self.url, **HTMX)
        self.assertNotContains(response, "start-unpullable")
        self.assertContains(response, "1 image could not be checked")
        self.assertContains(response, "The start uses the copy in the library.")

    def test_get_without_htmx(self) -> None:
        """Opened directly: back to the lab page."""
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("labs:detail", args=[self.lab.pk]))

    def test_read_only(self) -> None:
        """A user with read access cannot open the dialog or start."""
        reader = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        self.assertEqual(self.client.get(self.url, **HTMX).status_code, 403)
        self.assertEqual(self.client.post(self.url, **HTMX).status_code, 403)

    def post(self, data: dict) -> Operation:
        """Post the dialog; return the start operation."""
        with (
            mock.patch("apps.operations.tasks.check_image_updates.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self.url, data, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], reverse("labs:detail", args=[self.lab.pk]))
        return Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_START)

    def test_post_with_the_update_chosen(self) -> None:
        """Switch on and the image ticked: the start pulls it."""
        operation = self.post({"pull_updates": "on", "update": [SRL_IMAGE]})
        self.assertEqual(operation.options["update_images"], [SRL_IMAGE])

    def test_post_switch_off(self) -> None:
        """Switch off: nothing pulled, whatever boxes come with it."""
        operation = self.post({"update": [SRL_IMAGE]})
        self.assertEqual(operation.options["update_images"], [])

    def test_post_setting_on(self) -> None:
        """Setting on: the start follows the setting."""
        self.lab.update_images_at_start = True
        self.lab.save()
        operation = self.post({})
        self.assertEqual(operation.options["update_images"], PULL_ALL)

    def test_post_refused(self) -> None:
        """A refused start comes back in the dialog with the reason (422)."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        with self.registry_gives(OLD):
            response = self.client.post(self.url, {}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "The lab was not started", status_code=422)
        self.assertContains(response, "cannot start", status_code=422)

    def test_post_refused_without_htmx(self) -> None:
        """Without HTMX: a message on the lab page."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        response = self.client.post(self.url, {})
        self.assertRedirects(response, reverse("labs:detail", args=[self.lab.pk]))

    def test_start_button(self) -> None:
        """The lab page has a Start button for a startable lab, none once deploying."""
        page = reverse("labs:detail", args=[self.lab.pk])
        self.assertContains(self.client.get(page), f'hx-get="{self.url}"')
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        self.assertNotContains(self.client.get(page), f'hx-get="{self.url}"')


class MissingImageTests(UpdatesTestCase):
    """An image the library does not hold, named with a declared registry: the start pulls it."""

    def setUp(self) -> None:
        """The library has no router image, the hosts neither."""
        super().setUp()
        HostImage.objects.all().delete()
        Image.objects.filter(reference=SRL_IMAGE).delete()

    def test_the_start_pulls_it_without_a_click(self) -> None:
        """No dialog, no setting: the image comes from its registry, then the jobs are made."""
        operation = self.start_queued()
        self.assertFalse(operation.jobs.exists(), "the jobs wait for the pull")
        with self.env(digest=NEW, config=SRL_IMAGE):
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        self.assertIn(f"updates: {SRL_IMAGE} is not in the library, pulling it from", operation.log)
        self.assertIn(f"updates: {SRL_IMAGE} pulled into the library", operation.log)
        image = Image.objects.live().get(reference=SRL_IMAGE)
        self.assertEqual(image.status, Image.Status.READY)
        self.assertIn(image.pk, self.images_payload_ids(operation))
        self.assertTrue(operation.jobs.filter(type=Job.Type.LAB_DEPLOY).exists())

    def test_a_pull_that_fails_fails_the_start_and_the_lab(self) -> None:
        """The registry refuses: the operation fails with the reason, the lab is failed."""
        operation = self.start_queued()
        with self.env(fail="denied: requested access to the resource is denied"):
            check_image_updates(operation.pk)
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn(f"{SRL_IMAGE} could not be pulled", operation.summary)
        self.assertFalse(operation.jobs.exists())
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.FAILED)

    def test_bare_name_rewrite_moves_the_topology_version(self) -> None:
        """A bare name pulled under its full reference: the nodes change, so does the version
        (a studio opened before gets a conflict, not a refusal of its forward change)."""
        self.lab.nodes.filter(image_reference=SRL_IMAGE).update(image_reference=SRL_TAG)
        operation = self.start_queued()
        version = Lab.objects.get(pk=self.lab.pk).topology_version
        target = PullTarget.build(self.registry, "nokia/srlinux", "25.7.1")
        with (
            mock.patch(
                "apps.operations.services.updates.lookup",
                return_value=mock.Mock(target=target),
            ),
            self.env(digest=NEW, config=SRL_IMAGE),
        ):
            check_image_updates(operation.pk)
        self.assertTrue(self.lab.nodes.filter(image_reference=SRL_IMAGE).exists())
        self.assertFalse(self.lab.nodes.filter(image_reference=SRL_TAG).exists())
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, version + 1)

    def test_old_pull_failing_after_stop_and_new_start_changes_nothing(self) -> None:
        """Start, Stop, Start again while the first pull runs: its failure leaves both alone."""
        first = self.start_queued()

        def stopped_and_started_again(operation):
            self.lab.refresh_from_db()
            stop = stop_lab(self.lab, self.user)
            run_job(stop.jobs.get(), {})
            self.lab.refresh_from_db()
            self.assertEqual(self.lab.state, Lab.State.STOPPED)
            self.second = self.start_queued()
            return f"{SRL_IMAGE} could not be pulled"

        with mock.patch(
            "apps.operations.services.labs.pull_missing_images",
            side_effect=stopped_and_started_again,
        ):
            check_image_updates(first.pk)
        first.refresh_from_db()
        self.second.refresh_from_db()
        self.lab.refresh_from_db()
        self.assertEqual(first.status, Operation.Status.CANCELLED)
        self.assertEqual(self.second.status, Operation.Status.QUEUED)
        self.assertEqual(self.lab.state, Lab.State.DEPLOYING)

    def test_an_undeclared_registry_is_not_pulled(self) -> None:
        """A host nobody declared is no registry NetStudio may pull from: the start is refused."""
        Registry.objects.filter(url="ghcr.io").delete()
        with self.assertRaisesMessage(LabActionRefused, "is not in the library"):
            start_lab(self.lab, self.user)
