"""Update of the daemon from NetStudio (the "Update from NetStudio" button)."""

import hashlib
import tempfile
from datetime import timedelta
from pathlib import Path

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.hosts.models import Host
from apps.hosts.tests.helpers import enroll, make_host, make_user
from apps.hosts.versions import _read_served_version
from apps.labs.tests.helpers import make_lab
from apps.operations.models import Job, Operation
from apps.operations.services.daemon_upgrade import (
    UpgradeRefused,
    can_upgrade,
    dispatch,
    note_report,
    request_upgrade,
    sweep,
    upgrade_payload,
)
from apps.operations.services.jobs import claim_job, finish_job, next_job
from apps.operations.services.operations import create_operation

SERVED = "0.5.0+9be11d0"
SELF = ["daemon.upgrade", "host.facts"]


class DaemonUpgradeTests(TestCase):
    """Ask, queue when idle, result, report, timeout, automatic update."""

    def setUp(self) -> None:
        self.dist = Path(tempfile.mkdtemp())
        (self.dist / "version.txt").write_text(SERVED + "\n")
        (self.dist / "netstudio-daemon-linux-amd64").write_bytes(b"amd64 build")
        (self.dist / "netstudio-daemon-linux-arm64").write_bytes(b"arm64 build")
        settings = override_settings(DAEMON_DIST_DIR=self.dist, DAEMON_MIN_VERSION="0.1.0")
        settings.enable()
        self.addCleanup(settings.disable)
        _read_served_version.cache_clear()
        self.addCleanup(_read_served_version.cache_clear)
        self.admin = make_user("admin")
        self.host = make_host()
        enroll(self.host, daemon_version="0.4.0+aaaaaaa")
        self.host.daemon_job_types = SELF
        self.host.save()

    def refresh(self):
        self.host.refresh_from_db()
        return self.host

    def upgrade_jobs(self):
        return Job.objects.filter(host=self.host, type=Job.Type.DAEMON_UPGRADE)

    def run_job(self, status: str, result: dict, error: str = "") -> Job:
        job = self.upgrade_jobs().get()
        claim_job(self.host, job.pk)
        return finish_job(self.host, job.pk, status, result, error)

    def test_payload_has_the_sha256_of_each_served_binary(self) -> None:
        self.assertEqual(
            upgrade_payload(),
            {
                "version": SERVED,
                "files": {
                    "netstudio-daemon-linux-amd64": hashlib.sha256(b"amd64 build").hexdigest(),
                    "netstudio-daemon-linux-arm64": hashlib.sha256(b"arm64 build").hexdigest(),
                },
            },
        )

    def test_update_now_queues_the_job_when_the_host_is_idle(self) -> None:
        request_upgrade(self.host, self.admin)
        job = self.upgrade_jobs().get()
        self.assertEqual(job.operation.kind, Operation.Kind.DAEMON_UPGRADE)
        self.assertEqual(job.payload["version"], SERVED)
        host = self.refresh()
        self.assertEqual(host.daemon_upgrade_state, "queued", "until the daemon answers")
        self.assertEqual(host.daemon_upgrade_target, SERVED)
        self.assertIsNone(dispatch(host), "the job is not queued twice")
        self.assertEqual(self.upgrade_jobs().count(), 1)

    def test_the_update_waits_for_the_operations_of_the_labs(self) -> None:
        lab = make_lab(self.admin, self.host)
        busy = create_operation(Operation.Kind.LAB_START, host=self.host, lab=lab)
        request_upgrade(self.host, self.admin)
        self.assertFalse(self.upgrade_jobs().exists())
        self.assertEqual(self.refresh().daemon_upgrade_state, "queued")
        self.assertEqual(sweep()["queued"], 0)
        busy.finish(Operation.Status.SUCCEEDED)
        self.assertEqual(sweep()["queued"], 1)
        self.assertEqual(sweep()["asked"], 0, "an update already queued is not asked again")
        self.assertEqual(self.upgrade_jobs().count(), 1)

    def test_the_update_waits_for_the_operations_of_the_host_itself(self) -> None:
        # A build, a push or a prune is cut by the restart as much as a lab start.
        for kind, job_type in (
            (Operation.Kind.IMAGE_BUILD, Job.Type.IMAGE_BUILD),
            (Operation.Kind.HOST_PRUNE, Job.Type.HOST_PRUNE),
        ):
            with self.subTest(kind):
                busy = create_operation(kind, host=self.host, jobs=[(job_type, {})])
                request_upgrade(self.host, self.admin)
                self.assertFalse(self.upgrade_jobs().exists())
                busy.finish(Operation.Status.SUCCEEDED)
                self.assertEqual(sweep()["queued"], 1)
                Operation.objects.filter(kind=Operation.Kind.DAEMON_UPGRADE).delete()
                self.host.daemon_upgrade_requested_at = None
                self.host.daemon_upgrade_target = ""
                self.host.save()

    def test_no_other_job_is_handed_out_until_the_new_daemon_reports(self) -> None:
        # A lab start asked during the download would run on a daemon about to
        # restart; it waits for the new one.
        lab = make_lab(self.admin, self.host)
        request_upgrade(self.host, self.admin)
        create_operation(
            Operation.Kind.LAB_START, host=self.host, lab=lab, jobs=[(Job.Type.LAB_DEPLOY, {})]
        )
        self.assertEqual(next_job(self.host).type, Job.Type.DAEMON_UPGRADE)
        self.run_job("succeeded", {"version": SERVED, "restart": True})
        self.assertEqual(self.refresh().daemon_upgrade_state, "updating")
        self.assertIsNone(next_job(self.host), "the old daemon gets nothing more")
        self.host.daemon_version = SERVED
        self.host.save()
        note_report(self.host)
        self.assertEqual(next_job(self.host).type, Job.Type.LAB_DEPLOY)

    def test_update_now_does_not_wait_for_terminals_the_automatic_one_does(self) -> None:
        # A terminal is an operation of its lab; Update now cuts it all the same.
        lab = make_lab(self.admin, self.host)
        create_operation(
            Operation.Kind.TERMINAL,
            host=self.host,
            lab=lab,
            jobs=[(Job.Type.TERMINAL_SESSION, {})],
        )
        request_upgrade(self.host, self.admin)
        self.assertTrue(self.upgrade_jobs().exists())

        Operation.objects.filter(kind=Operation.Kind.DAEMON_UPGRADE).delete()
        self.host.daemon_upgrade_target = ""
        self.host.save()
        request_upgrade(self.host, auto=True)
        self.assertFalse(self.upgrade_jobs().exists())
        self.assertEqual(self.refresh().daemon_upgrade_state, "queued")

    def test_success_then_report_ends_the_update(self) -> None:
        request_upgrade(self.host, self.admin)
        self.run_job(Job.Status.SUCCEEDED, {"version": SERVED, "restart": True})
        self.assertEqual(self.refresh().daemon_upgrade_state, "updating")
        host = self.refresh()
        host.daemon_version = SERVED
        host.save()
        note_report(host)
        host = self.refresh()
        self.assertEqual(host.daemon_upgrade_state, "")
        self.assertIn("update done", Operation.objects.get(kind="daemon_upgrade").log)

    def test_a_report_of_the_old_version_keeps_it_updating(self) -> None:
        request_upgrade(self.host, self.admin)
        self.run_job(Job.Status.SUCCEEDED, {"version": SERVED, "restart": True})
        note_report(self.refresh())
        self.assertEqual(self.refresh().daemon_upgrade_state, "updating")

    def test_a_failed_job_says_why(self) -> None:
        request_upgrade(self.host, self.admin)
        self.run_job(Job.Status.FAILED, {}, "The downloaded daemon does not match its SHA-256.")
        host = self.refresh()
        self.assertEqual(host.daemon_upgrade_state, "failed")
        self.assertIn("SHA-256", host.daemon_upgrade_error)

    def test_no_report_in_time_fails_the_update(self) -> None:
        request_upgrade(self.host, self.admin)
        self.run_job(Job.Status.SUCCEEDED, {"version": SERVED, "restart": True})
        later = timezone.now() + timedelta(minutes=3)
        self.assertEqual(sweep(now=later)["timed_out"], 1)
        host = self.refresh()
        self.assertEqual(host.daemon_upgrade_state, "failed")
        self.assertEqual(host.daemon_upgrade_error, f"No report of {SERVED} within 2 minutes.")

    def test_refused_reasons(self) -> None:
        self.host.daemon_job_types = ["host.facts"]
        self.host.save()
        self.assertIn("cannot update itself", can_upgrade(self.host))
        with self.assertRaises(UpgradeRefused):
            request_upgrade(self.host, self.admin)
        self.host.daemon_job_types = SELF
        self.host.daemon_version = SERVED
        self.host.save()
        self.assertIn("up to date", can_upgrade(self.host))
        with override_settings(DAEMON_SELF_UPDATE=False):
            self.assertIn("updated by hand", can_upgrade(self.host))

    def test_the_automatic_update_is_asked_once_per_version(self) -> None:
        self.assertEqual(sweep()["asked"], 1)
        self.run_job(Job.Status.FAILED, {}, "boom")
        self.assertEqual(sweep()["asked"], 0)
        self.assertEqual(self.upgrade_jobs().count(), 1)

    def test_no_automatic_update_when_switched_off(self) -> None:
        self.host.daemon_auto_update = False
        self.host.save()
        self.assertEqual(sweep()["asked"], 0)
        self.assertIsNone(dispatch(self.host))

    def test_the_automatic_update_takes_a_host_below_the_minimum(self) -> None:
        # A daemon below the minimum puts its host in error; it needs the update most.
        with override_settings(DAEMON_MIN_VERSION="0.5.0"):
            self.host.refresh_status()
            self.assertEqual(self.refresh().status, Host.Status.ERROR)
            self.assertEqual(sweep()["asked"], 1)
        self.assertEqual(self.upgrade_jobs().count(), 1)

    def test_a_host_in_maintenance_can_be_updated_now(self) -> None:
        # Maintenance hides the connection state; a connected daemon is updated.
        self.host.maintenance = True
        self.host.save()
        self.host.refresh_status()
        self.assertEqual(self.refresh().status, Host.Status.MAINTENANCE)
        self.assertEqual(can_upgrade(self.host), "")
        self.assertEqual(sweep()["asked"], 0, "the automatic update leaves maintenance alone")
        request_upgrade(self.host, self.admin)
        self.assertEqual(self.upgrade_jobs().count(), 1)

    def test_a_host_in_maintenance_with_no_daemon_says_so(self) -> None:
        self.host.maintenance = True
        self.host.last_seen_at = timezone.now() - timedelta(minutes=5)
        self.host.save()
        self.host.refresh_status()
        self.assertEqual(can_upgrade(self.refresh()), "The daemon is not connected.")

    def test_a_late_report_clears_the_failure(self) -> None:
        # The new daemon reports after the 2 minutes; the update did work.
        request_upgrade(self.host, self.admin)
        self.run_job(Job.Status.SUCCEEDED, {"version": SERVED, "restart": True})
        sweep(now=timezone.now() + timedelta(minutes=3))
        self.assertEqual(self.refresh().daemon_upgrade_state, "failed")
        host = self.refresh()
        host.daemon_version = SERVED
        host.save()
        note_report(host)
        host = self.refresh()
        self.assertEqual(host.daemon_upgrade_state, "")
        self.assertEqual(host.daemon_upgrade_error, "")
        self.assertIn("update done", Operation.objects.get(kind="daemon_upgrade").log)
