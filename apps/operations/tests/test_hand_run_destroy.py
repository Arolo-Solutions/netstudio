"""No ``lab.destroy`` under the name of a lab started by hand.

containerlab destroys by lab name: a stopped NetStudio lab whose name a lab started by hand
took since would remove the containers of that lab. Stop is refused; Delete and Force stop go
on without the destroy and say why in the operation log.
"""

from django.test import TestCase
from django.utils import timezone

from apps.hosts.models import UnmanagedLab
from apps.hosts.tests.helpers import enroll
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.operations.models import Job, Operation
from apps.operations.services import LabActionRefused, delete_lab, force_stop_lab, stop_lab

MESSAGE = "A lab started by hand with the same name, multivendor, runs on the host"


class HandRunDestroyTests(TestCase):
    """A NetStudio lab ``multivendor`` and, on its host, a lab started by hand of that name."""

    def setUp(self) -> None:
        """An online host, the lab owner, the lab, the hand-run lab."""
        self.host = make_host("clab-multivendor")
        enroll(self.host)
        self.user = make_user("bob")
        self.lab = make_lab(self.user, self.host, "multivendor")
        self.hand_run = UnmanagedLab.objects.create(
            host=self.host,
            name="multivendor",
            topology_file="/opt/lab/topology.clab.yml",
            seen_at=timezone.now(),
        )

    def set_state(self, state: str, **fields) -> Lab:
        """Put the lab in ``state`` and return it fresh."""
        Lab.objects.filter(pk=self.lab.pk).update(state=state, **fields)
        return Lab.objects.get(pk=self.lab.pk)

    def test_delete_of_a_stopped_lab_skips_the_destroy(self) -> None:
        """Delete goes on (nothing else to do: the lab goes at once), the log says why."""
        lab = self.set_state(Lab.State.STOPPED)
        operation = delete_lab(lab, self.user)
        operation.refresh_from_db()
        self.assertFalse(operation.jobs.filter(type=Job.Type.LAB_DESTROY).exists())
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertIn(f"Removal of the containers skipped. {MESSAGE}", operation.log)
        self.assertIn("containerlab destroy -t /opt/lab/topology.clab.yml", operation.log)
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_delete_without_hand_run_lab_destroys(self) -> None:
        """No lab started by hand of that name: the usual destroy."""
        self.hand_run.delete()
        lab = self.set_state(Lab.State.STOPPED)
        operation = delete_lab(lab, self.user)
        operation.refresh_from_db()
        self.assertTrue(operation.jobs.filter(type=Job.Type.LAB_DESTROY).exists())
        self.assertNotIn("Removal of the containers skipped", operation.log)

    def test_another_name_does_not_block(self) -> None:
        """A lab started by hand under another name changes nothing."""
        UnmanagedLab.objects.filter(pk=self.hand_run.pk).update(name="multivendor-r4")
        lab = self.set_state(Lab.State.RUNNING)
        operation = stop_lab(lab, self.user)
        self.assertTrue(operation.jobs.filter(type=Job.Type.LAB_DESTROY).exists())

    def test_stop_is_refused(self) -> None:
        """Destroy (stop) of a running lab: refused, nothing queued, the lab keeps its state."""
        lab = self.set_state(Lab.State.RUNNING)
        with self.assertRaisesMessage(LabActionRefused, MESSAGE):
            stop_lab(lab, self.user)
        self.assertFalse(Operation.objects.filter(lab=self.lab).exists())
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).state, Lab.State.RUNNING)

    def test_force_stop_sends_nothing(self) -> None:
        """Force stop marks the lab stopped without a destroy; the leftovers stay flagged."""
        lab = self.set_state(Lab.State.RUNNING)
        operation = force_stop_lab(lab, self.user)
        operation.refresh_from_db()
        self.assertFalse(operation.jobs.exists())
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertIn("nothing sent to the host", operation.log)
        lab.refresh_from_db()
        self.assertEqual(lab.state, Lab.State.STOPPED)
        self.assertTrue(lab.cleanup_pending)
