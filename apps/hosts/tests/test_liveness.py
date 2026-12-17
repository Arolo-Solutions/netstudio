"""Host liveness and check retention run by Celery beat, with frozen time."""

from datetime import UTC, datetime, timedelta

import time_machine
from django.conf import settings
from django.test import TestCase

from apps.hosts import tasks
from apps.hosts.models import Host, HostCheck
from apps.hosts.services import revoke_daemon, set_maintenance
from apps.hosts.tests.helpers import enroll, make_host
from config.celery import app as celery_app

T0 = datetime(2026, 10, 22, 9, 0, tzinfo=UTC)


def at(seconds: float):
    """Freeze the clock ``seconds`` after T0."""
    return time_machine.travel(T0 + timedelta(seconds=seconds), tick=False)


class LivenessTests(TestCase):
    """``check_host_liveness`` turns silent hosts offline after 60 s."""

    def setUp(self) -> None:
        """An online host last seen at T0."""
        with at(0):
            self.host = make_host("h1")
            enroll(self.host)
        self.host.refresh_from_db()
        self.assertEqual(self.host.status, Host.Status.ONLINE)

    def status(self, host=None) -> str:
        """Return the stored status of ``host``."""
        return Host.objects.get(pk=(host or self.host).pk).status

    def test_offline_after_one_minute(self) -> None:
        """Still online at 60 s, offline at 61 s; reported once."""
        with at(60):
            self.assertEqual(tasks.check_host_liveness()["changed"], {})
        self.assertEqual(self.status(), Host.Status.ONLINE)
        with at(61):
            result = tasks.check_host_liveness()
        self.assertEqual(result, {"changed": {self.host.pk: "offline"}, "expired": []})
        self.assertEqual(self.status(), Host.Status.OFFLINE)
        with at(90):
            self.assertEqual(tasks.check_host_liveness()["changed"], {})

    def test_back_online_with_news(self) -> None:
        """A host seen again is online at the next check, even if its report was missed."""
        with at(120):
            tasks.check_host_liveness()
            Host.objects.filter(pk=self.host.pk).update(last_seen_at=T0 + timedelta(seconds=115))
            self.assertEqual(
                tasks.check_host_liveness()["changed"], {self.host.pk: Host.Status.ONLINE}
            )

    def test_error_host_goes_offline(self) -> None:
        """A host in error that stops reporting is offline, its error message cleared."""
        with at(0):
            broken = make_host("h2")
            enroll(broken, docker_ok=False, docker_error="Cannot connect to Docker")
        self.assertEqual(self.status(broken), Host.Status.ERROR)
        with at(61):
            tasks.check_host_liveness()
        broken.refresh_from_db()
        self.assertEqual((broken.status, broken.error_message), (Host.Status.OFFLINE, ""))

    def test_pending_maintenance_and_revoked_keep_their_status(self) -> None:
        """Silence changes nothing for a pending host, a host in maintenance or a revoked one."""
        with at(0):
            pending = make_host("h2")
            in_maintenance = make_host("h3")
            enroll(in_maintenance)
            set_maintenance(in_maintenance, True)
            revoked = make_host("h4")
            enroll(revoked)
            revoke_daemon(revoked)
        with at(3600):
            changed = tasks.check_host_liveness()["changed"]
        self.assertEqual(changed, {self.host.pk: Host.Status.OFFLINE})
        self.assertEqual(self.status(pending), Host.Status.PENDING)
        self.assertEqual(self.status(in_maintenance), Host.Status.MAINTENANCE)
        self.assertEqual(self.status(revoked), Host.Status.OFFLINE)

    def test_steady_state_writes_nothing(self) -> None:
        """When no status changes, the check reads the hosts and the held jobs, nothing more."""
        with at(30), self.assertNumQueries(2):
            tasks.check_host_liveness()


class PurgeChecksTests(TestCase):
    """``purge_host_checks`` deletes the checks older than 30 days."""

    def test_purge(self) -> None:
        """Checks of 31 days go, those of 29 days and today stay."""
        host = make_host()
        for days in (31, 29, 0):
            with at(-days * 86400):
                HostCheck.objects.create(host=host, ok=True, summary=f"{days} days")
        with at(0):
            self.assertEqual(tasks.purge_host_checks(), 1)
        self.assertEqual(
            sorted(HostCheck.objects.values_list("summary", flat=True)), ["0 days", "29 days"]
        )
        with at(0):
            self.assertEqual(tasks.purge_host_checks(), 0)


class BeatScheduleTests(TestCase):
    """The beat schedule names registered tasks, with the expected periods."""

    def test_schedule(self) -> None:
        """Liveness every 30 s, the purge once a day, both through the database scheduler."""
        celery_app.loader.import_default_modules()
        schedule = settings.CELERY_BEAT_SCHEDULE
        for entry in schedule.values():
            self.assertIn(entry["task"], celery_app.tasks)
        self.assertEqual(schedule["check-host-liveness"]["schedule"], 30.0)
        purge = schedule["purge-host-checks"]["schedule"]
        self.assertEqual((purge.hour, purge.minute), ({3}, {17}))
        self.assertEqual(settings.CELERY_BEAT_SCHEDULER, "config.beat:DatabaseScheduler")
