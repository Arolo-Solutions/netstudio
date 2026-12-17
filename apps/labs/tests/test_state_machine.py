"""Lab state machine: every allowed and every refused transition, table-driven."""

from itertools import product

from django.test import TestCase

from apps.labs.models import InvalidTransition, Lab
from apps.labs.tests.helpers import make_host, make_lab, make_user

S = Lab.State

#: The allowed transitions, written out again so that a change of ``Lab.TRANSITIONS`` shows here.
ALLOWED = {
    (S.DRAFT, S.DEPLOYING),
    (S.STOPPED, S.DEPLOYING),
    (S.STOPPED, S.DEGRADED),
    (S.FAILED, S.DEPLOYING),
    (S.FAILED, S.STOPPING),
    (S.DEPLOYING, S.RUNNING),
    (S.DEPLOYING, S.DEGRADED),
    (S.DEPLOYING, S.FAILED),
    (S.DEPLOYING, S.STOPPING),
    (S.RUNNING, S.STOPPING),
    (S.RUNNING, S.PAUSING),
    (S.RUNNING, S.DEGRADED),
    (S.DEGRADED, S.RUNNING),
    (S.DEGRADED, S.STOPPING),
    (S.DEGRADED, S.PAUSING),
    (S.PAUSING, S.PAUSED),
    (S.PAUSING, S.FAILED),
    (S.PAUSED, S.RESUMING),
    (S.PAUSED, S.STOPPING),
    (S.PAUSED, S.DEGRADED),
    (S.RESUMING, S.RUNNING),
    (S.RESUMING, S.DEGRADED),
    (S.RESUMING, S.FAILED),
    (S.STOPPING, S.STOPPED),
    (S.STOPPING, S.FAILED),
}

#: "any deployed state -> stopped (force stop only)", ``failed -> stopped (force stop)``.
FORCE_STOP_FROM = {
    S.DEPLOYING,
    S.RUNNING,
    S.DEGRADED,
    S.PAUSING,
    S.PAUSED,
    S.RESUMING,
    S.STOPPING,
    S.FAILED,
}


class TransitionTableTests(TestCase):
    """``transition_to`` against the full table, with and without force."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One lab; each case puts it in its start state directly in the database."""
        owner = make_user("alice")
        cls.lab = make_lab(owner, make_host())

    def put_in(self, state: str) -> Lab:
        """Return the lab stored in ``state`` (test setup only: bypasses the machine)."""
        Lab.objects.filter(pk=self.lab.pk).update(state=state, cleanup_pending=False)
        return Lab.objects.get(pk=self.lab.pk)

    def test_every_transition(self) -> None:
        """All 100 pairs: allowed ones change the state, the others raise and change nothing."""
        for current, target in product(S.values, S.values):
            with self.subTest(current=current, target=target):
                lab = self.put_in(current)
                if (current, target) in ALLOWED:
                    lab.transition_to(target, reason="test")
                    stored = Lab.objects.get(pk=lab.pk)
                    self.assertEqual((lab.state, stored.state), (target, target))
                    self.assertFalse(stored.cleanup_pending)
                else:
                    with self.assertRaises(InvalidTransition):
                        lab.transition_to(target, reason="test")
                    self.assertEqual(Lab.objects.get(pk=lab.pk).state, current)

    def test_every_force_stop(self) -> None:
        """Force: only ``-> stopped``, from every deployed state; it sets ``cleanup_pending``."""
        for current, target in product(S.values, S.values):
            with self.subTest(current=current, target=target):
                lab = self.put_in(current)
                if target == S.STOPPED and current in FORCE_STOP_FROM:
                    lab.transition_to(target, reason="force stop", force=True)
                    stored = Lab.objects.get(pk=lab.pk)
                    self.assertEqual(stored.state, S.STOPPED)
                    self.assertTrue(stored.cleanup_pending)
                else:
                    with self.assertRaises(InvalidTransition):
                        lab.transition_to(target, reason="force stop", force=True)
                    stored = Lab.objects.get(pk=lab.pk)
                    self.assertEqual(stored.state, current)
                    self.assertFalse(stored.cleanup_pending)

    def test_table_matches_model(self) -> None:
        """``Lab.TRANSITIONS`` and ``DEPLOYED_STATES`` are the table above."""
        model_pairs = {(a, b) for a, targets in Lab.TRANSITIONS.items() for b in targets}
        self.assertEqual(model_pairs, ALLOWED)
        self.assertEqual(Lab.DEPLOYED_STATES, FORCE_STOP_FROM)


class TransitionDetailsTests(TestCase):
    """What a transition writes, and what it reads."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A draft lab."""
        cls.owner = make_user("alice")
        cls.host = make_host()

    def test_new_lab_is_draft(self) -> None:
        """A lab starts in ``draft``."""
        lab = make_lab(self.owner, self.host)
        self.assertEqual(lab.state, S.DRAFT)
        self.assertFalse(lab.is_deployed)
        self.assertTrue(lab.is_editable)

    def test_state_changed_at_moves(self) -> None:
        """``state_changed_at`` is set on each transition."""
        lab = make_lab(self.owner, self.host)
        before = lab.state_changed_at
        lab.transition_to(S.DEPLOYING, reason="start")
        self.assertGreater(lab.state_changed_at, before)
        self.assertEqual(Lab.objects.get(pk=lab.pk).state_changed_at, lab.state_changed_at)

    def test_reads_the_stored_state(self) -> None:
        """A stale instance cannot leave a state the lab already left."""
        lab = make_lab(self.owner, self.host)
        stale = Lab.objects.get(pk=lab.pk)
        lab.transition_to(S.DEPLOYING, reason="start")
        with self.assertRaises(InvalidTransition):
            stale.transition_to(S.DEPLOYING, reason="second start")

    def test_unknown_state(self) -> None:
        """An unknown target state is refused."""
        lab = make_lab(self.owner, self.host)
        with self.assertRaises(InvalidTransition):
            lab.transition_to("exploded", reason="test")

    def test_save_does_not_write_state(self) -> None:
        """A stale instance saved after a transition keeps the new state."""
        lab = make_lab(self.owner, self.host)
        stale = Lab.objects.get(pk=lab.pk)
        lab.transition_to(S.DEPLOYING, reason="start")
        stale.description = "edited meanwhile"
        stale.save()
        stored = Lab.objects.get(pk=lab.pk)
        self.assertEqual((stored.state, stored.description), (S.DEPLOYING, "edited meanwhile"))
        self.assertFalse(Lab._meta.get_field("state").editable)

    def test_state_never_in_update_fields(self) -> None:
        """``save(update_fields=["state"])`` is refused."""
        lab = make_lab(self.owner, self.host)
        lab.state = S.RUNNING
        with self.assertRaises(ValueError):
            lab.save(update_fields=["state"])
        self.assertEqual(Lab.objects.get(pk=lab.pk).state, S.DRAFT)

    def test_logged_with_reason(self) -> None:
        """The transition is logged with its reason."""
        lab = make_lab(self.owner, self.host)
        with self.assertLogs("apps.labs.models.lab", level="INFO") as logs:
            lab.transition_to(S.DEPLOYING, reason="started by alice")
        self.assertIn("draft -> deploying (started by alice)", logs.output[0])
