"""The "Refresh" button of the host page: a ``host.facts`` job."""

import json

from django.test import TestCase

from apps.accounts.roles import Role
from apps.hosts.services import revoke_daemon
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.operations.models import Job, Operation


class HostRefreshTests(TestCase):
    """Refresh queues one host.facts job, through HTMX or a plain POST."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and an online host."""
        cls.admin = make_user("admin")
        cls.host = make_host("lab-host-1")
        enroll(cls.host)

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)
        self.url = f"/hosts/{self.host.pk}/"

    def test_button_on_an_enrolled_host(self) -> None:
        """The page has the button; a pending or revoked host has none."""
        self.assertContains(self.client.get(self.url), f'hx-post="{self.url}refresh"')
        pending = make_host("lab-host-2")
        self.assertNotContains(
            self.client.get(f"/hosts/{pending.pk}/"), f"/hosts/{pending.pk}/refresh"
        )
        revoke_daemon(self.host)
        self.assertNotContains(self.client.get(self.url), f'hx-post="{self.url}refresh"')

    def test_htmx_refresh(self) -> None:
        """HTMX: a toast, one queued host.facts job by the administrator."""
        response = self.client.post(f"{self.url}refresh", **HTMX)
        self.assertEqual(response.status_code, 204)
        trigger = json.loads(response["HX-Trigger"])
        self.assertEqual(trigger["notify"]["message"], "Daemon asked for a fresh report")
        self.client.post(f"{self.url}refresh", **HTMX)
        operation = Operation.objects.get()
        self.assertEqual((operation.kind, operation.user), ("host_check", self.admin))
        self.assertEqual(Job.objects.get().type, Job.Type.HOST_FACTS)

    def test_full_page_refresh(self) -> None:
        """Without HTMX: back to the host page with a message; GET goes back too."""
        response = self.client.post(f"{self.url}refresh")
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertContains(self.client.get(self.url), "Daemon asked for a fresh report")
        response = self.client.get(f"{self.url}refresh")
        self.assertRedirects(response, self.url, fetch_redirect_response=False)

    def test_administrators_only(self) -> None:
        """Lab users get 403 and no job."""
        self.client.force_login(make_user("user", Role.LAB_USER))
        self.assertEqual(self.client.post(f"{self.url}refresh").status_code, 403)
        self.assertFalse(Job.objects.exists())

    def test_offline_host_refresh_waits(self) -> None:
        """An offline daemon: the job waits for it and the toast says so, not a success."""
        self.host.last_seen_at = None
        self.host.save()
        self.host.refresh_status()
        response = self.client.post(f"{self.url}refresh", **HTMX)
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["status"], "warning")
        self.assertIn("offline", notify["message"])
        self.assertEqual(Job.objects.get().type, Job.Type.HOST_FACTS)

    def test_checks_tab_follows_new_checks(self) -> None:
        """The Checks tab polls itself and its fragment updates the tab count out of band."""
        page = self.client.get(self.url, {"tab": "checks"})
        self.assertContains(page, f'hx-get="{self.url}?tab=checks" hx-trigger="every 5s"')
        self.assertContains(page, '<span class="cnt" id="checks-count">0</span>', html=True)
        self.host.checks.create(ok=True, summary="Refresh")
        fragment = self.client.get(
            self.url, {"tab": "checks"}, HTTP_HX_TARGET="tab-content", **HTMX
        )
        self.assertContains(fragment, 'id="checks-count" hx-swap-oob="true">1</span>')
        self.assertContains(fragment, "Refresh")

    def test_checks_tab_filters_by_status(self) -> None:
        """?status=error lists only the failed checks, counts each status, and polls that filter."""
        self.host.checks.create(ok=True, summary="all good")
        self.host.checks.create(ok=False, summary="docker not reachable")
        page = self.client.get(self.url, {"tab": "checks", "status": "error"})
        self.assertContains(page, "docker not reachable")
        self.assertNotContains(page, "all good")
        self.assertContains(page, f'hx-get="{self.url}?tab=checks&amp;status=error"')
        self.assertContains(page, 'data-check-status="ok">OK <span class="ns-muted">1</span>')
        self.assertContains(page, 'data-check-status="error">Error <span class="ns-muted">1</span>')
        unknown = self.client.get(self.url, {"tab": "checks", "status": "nope"})
        self.assertContains(unknown, "all good")
        self.assertContains(unknown, "docker not reachable")

    def test_checks_tab_has_pages_of_50(self) -> None:
        """Past 50 checks the tab has a pager; page 2 shows the rest and polls page 2."""
        model = self.host.checks.model
        self.host.checks.bulk_create(
            [model(host=self.host, ok=True, summary=f"check {i}") for i in range(55)]
        )
        first = self.client.get(self.url, {"tab": "checks"})
        self.assertContains(first, "Showing 1 to 50 of 55")
        second = self.client.get(self.url, {"tab": "checks", "page": 2})
        self.assertContains(second, "Showing 51 to 55 of 55")
        self.assertContains(
            second, f'hx-get="{self.url}?tab=checks&amp;page=2" hx-trigger="every 5s"'
        )
