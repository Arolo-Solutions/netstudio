"""A move still running when the server loses the package that runs moves."""

from unittest import mock, skipUnless

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from apps.catalog.tests.helpers import make_template
from apps.hosts.tests.helpers import enroll
from apps.labs.models import VolumeArchive
from apps.labs.services import volume_archives as archives
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.operations import handlers
from apps.operations.models import Job, Operation
from apps.operations.services import claim_job, create_operation, finish_job
from apps.operations.services.jobs import next_job
from apps.operations.services.unfinished_moves import end_unfinished_move, refuse_volume_job


class UnfinishedMoveTests(TestCase):
    """The move stops before the cleanup of the source host."""

    def test_import_ends_without_the_package(self) -> None:
        """The import fails, the lab stays, and the volumes of the source are never removed."""
        source, target = make_host("lab-host-1"), make_host("lab-host-2")
        enroll(source)
        enroll(target)
        user = make_user("alice")
        lab = make_lab(user, source)
        volume = lab.volumes.create(node=make_node(lab, make_template()), name="data", path="/data")
        operation = create_operation(
            Operation.Kind.LAB_MOVE,
            host=target,
            lab=lab,
            user=user,
            jobs=[(Job.Type.VOLUME_IMPORT, {"volume": "netstudio-1-1"})],
        )
        Job.objects.create(
            operation=operation, host=source, type=Job.Type.VOLUMES_REMOVE, payload={}, sequence=1
        )
        archives.new_archive(operation, volume, source, target)
        job = operation.jobs.get(type=Job.Type.VOLUME_IMPORT)
        claim_job(target, job.pk)
        with (
            mock.patch.dict(handlers._handlers, {Job.Type.VOLUME_IMPORT: refuse_volume_job}),
            mock.patch.dict(
                handlers._operation_handlers, {Operation.Kind.LAB_MOVE: end_unfinished_move}
            ),
            self.assertLogs("apps.operations.services.jobs", "ERROR"),
        ):
            finish_job(target, job.pk, Job.Status.SUCCEEDED, {})
        operation.refresh_from_db()
        lab.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("the move was stopped", operation.log)
        self.assertIsNone(next_job(source), "the source host must not remove its volumes")
        self.assertEqual(lab.host, source)
        self.assertFalse(VolumeArchive.objects.exists())


@skipUnless(settings.EDITION.name == "Core", "another edition is installed")
class CoreHandlerTests(SimpleTestCase):
    """Core registers the handlers."""

    def test_registered(self) -> None:
        """Both volume jobs and the end of a move have them."""
        for job_type in (Job.Type.VOLUME_EXPORT, Job.Type.VOLUME_IMPORT):
            self.assertIs(handlers.handler_for(job_type), refuse_volume_job)
        self.assertIs(handlers.operation_handler_for(Operation.Kind.LAB_MOVE), end_unfinished_move)
