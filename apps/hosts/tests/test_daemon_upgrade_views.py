"""Update now, the automatic switch and the daemon states of the host page."""

import re
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.hosts.versions import _read_served_version
from apps.operations.models import Job, Operation
from apps.operations.services.daemon_upgrade import request_upgrade
from apps.operations.services.operations import create_operation

SERVED = "0.5.0+9be11d0"


class UpgradeViewTests(TestCase):
    """The modal, the ask, the switch, the callouts and the list badge."""

    def setUp(self) -> None:
        dist = Path(tempfile.mkdtemp())
        (dist / "version.txt").write_text(SERVED)
        (dist / "netstudio-daemon-linux-amd64").write_bytes(b"amd64 build")
        settings = override_settings(DAEMON_DIST_DIR=dist, DAEMON_MIN_VERSION="0.1.0")
        settings.enable()
        self.addCleanup(settings.disable)
        _read_served_version.cache_clear()
        self.addCleanup(_read_served_version.cache_clear)
        self.admin = make_user("admin")
        self.client.force_login(self.admin)
        self.host = make_host()
        enroll(self.host, daemon_version="0.4.0+aaaaaaa")
        self.host.daemon_job_types = ["daemon.upgrade", "host.facts"]
        self.host.save()
        self.url = reverse("hosts:upgrade", args=[self.host.pk])
        self.detail = reverse("hosts:detail", args=[self.host.pk])

    def test_lab_users_cannot_update(self) -> None:
        self.client.force_login(make_user("lab-user", Role.LAB_USER))
        self.assertEqual(self.client.get(self.url, **HTMX).status_code, 403)
        self.assertEqual(self.client.post(self.url, **HTMX).status_code, 403)

    def test_modal_counts_the_open_terminals(self) -> None:
        create_operation(
            Operation.Kind.TERMINAL, host=self.host, jobs=[(Job.Type.TERMINAL_SESSION, {})]
        )
        page = self.client.get(self.url, **HTMX).content.decode()
        self.assertIn(SERVED, page)
        self.assertIn("1 web terminal or capture open", page)
        self.assertIn("Update now</button>", page)

    def test_update_now_queues_the_job(self) -> None:
        response = self.client.post(self.url, {"tab": "daemon"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], f"{self.detail}?tab=daemon")
        self.assertTrue(Job.objects.filter(type=Job.Type.DAEMON_UPGRADE).exists())

    def test_an_old_daemon_keeps_the_command(self) -> None:
        self.host.daemon_job_types = []
        self.host.save()
        page = self.client.get(f"{self.detail}?tab=daemon").content.decode()
        self.assertNotIn('data-action="daemon-upgrade"', page)
        self.assertIn("cannot update itself yet", page)
        self.assertIn("--upgrade", page)
        modal = self.client.get(self.url, **HTMX).content.decode()
        self.assertIn("cannot update itself", modal)
        self.assertNotIn("Update now</button>", modal)
        self.client.post(self.url, **HTMX)
        self.assertFalse(Job.objects.filter(type=Job.Type.DAEMON_UPGRADE).exists())

    def test_daemon_tab_offers_update_now_and_the_switch(self) -> None:
        page = self.client.get(f"{self.detail}?tab=daemon").content.decode()
        self.assertIn('data-action="daemon-upgrade"', page)
        self.assertIn('id="daemon-auto" name="auto" checked', page)

    def test_switch_turns_automatic_update_off_and_on(self) -> None:
        url = reverse("hosts:auto-update", args=[self.host.pk])
        self.client.post(url, {}, **HTMX)
        self.host.refresh_from_db()
        self.assertFalse(self.host.daemon_auto_update)
        self.client.post(url, {"auto": "on"}, **HTMX)
        self.host.refresh_from_db()
        self.assertTrue(self.host.daemon_auto_update)

    def test_switching_off_drops_a_queued_automatic_update(self) -> None:
        # An automatic update waiting for the host to be idle is dropped with the
        # switch; an Update now is kept.
        create_operation(
            Operation.Kind.HOST_PRUNE, host=self.host, jobs=[(Job.Type.HOST_PRUNE, {})]
        )
        request_upgrade(self.host, auto=True)
        self.host.refresh_from_db()
        self.assertEqual(self.host.daemon_upgrade_state, "queued")
        url = reverse("hosts:auto-update", args=[self.host.pk])
        self.client.post(url, {}, **HTMX)
        self.host.refresh_from_db()
        self.assertEqual(self.host.daemon_upgrade_state, "")
        request_upgrade(self.host, self.admin)
        self.client.post(url, {}, **HTMX)
        self.host.refresh_from_db()
        self.assertEqual(self.host.daemon_upgrade_state, "queued")

    def test_states_show_on_the_page_and_the_list(self) -> None:
        self.client.post(self.url, **HTMX)
        job = Job.objects.get(type=Job.Type.DAEMON_UPGRADE)
        Job.objects.filter(pk=job.pk).update(status=Job.Status.FAILED)
        self.host.refresh_from_db()
        self.host.daemon_upgrade_requested_at = None  # as apply_upgrade_result does
        self.host.daemon_upgrade_error = "The downloaded daemon does not match its SHA-256."
        self.host.save()
        page = self.client.get(self.detail).content.decode()
        self.assertIn("Daemon update failed", page)
        self.assertIn("does not match its SHA-256", page)
        listing = self.client.get(reverse("hosts:list")).content.decode()
        self.assertIn("Update failed", listing)

    def test_the_page_reloads_when_the_update_state_changes(self) -> None:
        # The poll once keyed on the host status only, which an update does not change.
        page = self.client.get(self.detail).content.decode()
        seen = re.search(r'status\?seen=([^"]*)"', page).group(1)
        status = reverse("hosts:status", args=[self.host.pk]) + "?seen=" + seen
        self.assertNotIn("HX-Refresh", self.client.get(status, **HTMX).headers)
        self.host.daemon_upgrade_requested_at = timezone.now()
        self.host.save()
        self.assertEqual(self.client.get(status, **HTMX).headers.get("HX-Refresh"), "true")
