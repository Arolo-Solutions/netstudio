"""End-of-operation toast on every page: ``GET /activity/ended/``."""

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.operations.models import Operation
from apps.operations.services import notify

HTMX = {"HTTP_HX_REQUEST": "true"}


class EndedOperationsTests(TestCase):
    """The shell poll tells the user the end of the long operations they asked for."""

    def setUp(self) -> None:
        """A lab user with a lab and a signed-in client."""
        self.user = make_user("alice")
        self.host = make_host()
        self.lab = make_lab(self.user, self.host)
        self.client.force_login(self.user)
        self.url = reverse("operations:ended")

    def poll(self, page: str = "/") -> dict | None:
        """Poll as the shell of ``page`` does; return the ``notify`` detail, or None."""
        response = self.client.get(self.url, HTTP_HX_CURRENT_URL=f"http://testserver{page}", **HTMX)
        self.assertEqual(response.status_code, 204)
        header = response.headers.get("HX-Trigger")
        if not header:
            return None
        detail = json.loads(header)["notify"]
        # The end of an operation stays until the user closes it (main.js).
        self.assertIs(detail.pop("sticky"), True)
        return detail

    def end(self, kind: str, status: str, lab=None, user=None, summary: str = "") -> Operation:
        """Create an operation of ``kind`` that ends now with ``status``."""
        operation = Operation.objects.create(
            kind=kind, lab=lab or self.lab, host=self.host, user=user or self.user
        )
        operation.finish(status, summary)
        return operation

    def test_stop_from_the_list_is_told_on_the_list(self) -> None:
        """A stop asked from the list ends while the list is open: success toast, once."""
        self.assertIsNone(self.poll())  # first poll of the session: the cursor is set
        self.end(Operation.Kind.LAB_STOP, Operation.Status.SUCCEEDED)
        self.assertEqual(self.poll(), {"status": "success", "message": "dc-fabric: Stop lab done"})
        self.assertIsNone(self.poll())

    def test_failure_is_told_after_a_reload(self) -> None:
        """A start that fails while the user moves to another page is told on the next one."""
        self.poll(f"/labs/{self.lab.pk}/")
        self.end(Operation.Kind.LAB_START, Operation.Status.FAILED, summary="Image transfer failed")
        self.assertEqual(
            self.poll("/hosts/"),
            {"status": "error", "message": "dc-fabric: Start lab failed: Image transfer failed"},
        )

    def test_lab_page_tells_its_own(self) -> None:
        """On the page of the lab, its own poll tells the end: not twice, not later either."""
        self.poll()
        self.end(Operation.Kind.LAB_START, Operation.Status.SUCCEEDED)
        self.assertIsNone(self.poll(f"/labs/{self.lab.pk}/"))
        self.assertIsNone(self.poll())

    def test_only_own_long_operations(self) -> None:
        """Another user's operation and a topology save are not told."""
        self.poll()
        bob = make_user("bob")
        self.end(Operation.Kind.LAB_START, Operation.Status.SUCCEEDED, user=bob)
        self.end(Operation.Kind.TOPOLOGY_SAVE, Operation.Status.SUCCEEDED)
        self.assertIsNone(self.poll())

    def test_old_ends_are_not_told(self) -> None:
        """A session back after hours is not flooded with what ended long ago."""
        self.poll()
        operation = self.end(Operation.Kind.LAB_START, Operation.Status.SUCCEEDED)
        Operation.objects.filter(pk=operation.pk).update(
            finished_at=timezone.now() - timezone.timedelta(hours=2)
        )
        session = self.client.session
        session["operations_notified_until"] = (
            timezone.now() - timezone.timedelta(hours=3)
        ).isoformat()
        session.save()
        self.assertIsNone(self.poll())

    def test_any_role(self) -> None:
        """A viewer polls too (no 403 on every page); anonymous goes to the login page."""
        self.client.force_login(make_user("vera", Role.VIEWER))
        self.assertIsNone(self.poll())
        self.client.logout()
        response = self.client.get(self.url, **HTMX)
        self.assertIn("HX-Redirect", response.headers)

    def test_shell_polls_on_every_page(self) -> None:
        """base.html carries the poll for signed-in users."""
        response = self.client.get(reverse("core:home"))
        self.assertContains(response, f'hx-get="{self.url}"')


class RedeployStartTests(TestCase):
    """The people a lab is shared with are told on any page when an Apply now starts on it."""

    def setUp(self) -> None:
        """Bob owns the lab and redeploys it; Alice, who shares it, is on another page."""
        self.bob = make_user("bob")
        self.bob.first_name, self.bob.last_name = "Bob", "Martin"
        self.bob.save()
        self.alice = make_user("alice")
        self.host = make_host()
        self.lab = make_lab(self.bob, self.host)
        self.client.force_login(self.alice)
        self.url = reverse("operations:ended")

    def poll(self, page: str = "/") -> dict | None:
        """Poll as the shell of ``page`` does; return the ``notify`` detail, or None."""
        response = self.client.get(self.url, HTTP_HX_CURRENT_URL=f"http://testserver{page}", **HTMX)
        self.assertEqual(response.status_code, 204)
        header = response.headers.get("HX-Trigger")
        if not header:
            return None
        detail = json.loads(header)["notify"]
        # The end of an operation stays until the user closes it (main.js).
        self.assertIs(detail.pop("sticky"), True)
        return detail

    def redeploy(self, notified: list[int]) -> Operation:
        """Create Bob's Apply now in progress, ``notified`` listing the people told."""
        return Operation.objects.create(
            kind=Operation.Kind.LAB_REDEPLOY,
            lab=self.lab,
            host=self.host,
            user=self.bob,
            status=Operation.Status.RUNNING,
            options={"notified": notified},
        )

    def test_told_once_on_any_page(self) -> None:
        """A warning toast on the next poll, then nothing until it ends."""
        self.poll()
        self.redeploy([self.alice.pk])
        self.assertEqual(
            self.poll("/hosts/"),
            {
                "status": "warning",
                "message": "Bob M. is redeploying dc-fabric to apply port forward changes:"
                " your sessions to its nodes are cut",
            },
        )
        self.assertIsNone(self.poll())

    def test_told_on_the_first_poll_too(self) -> None:
        """A redeploy in progress is told even on the first poll of the session."""
        self.redeploy([self.alice.pk])
        self.assertEqual(self.poll()["status"], "warning")

    def test_not_notified_users(self) -> None:
        """Someone not listed in the operation (no share) is not told; nor is an ended one."""
        self.poll()
        ended = self.redeploy([self.alice.pk])
        ended.finish(Operation.Status.SUCCEEDED)
        self.redeploy([])
        self.assertIsNone(self.poll())

    def test_lab_page_tells_its_own(self) -> None:
        """On the page of the lab, the progress panel says it: not told there, nor later."""
        self.poll()
        self.redeploy([self.alice.pk])
        self.assertIsNone(self.poll(f"/labs/{self.lab.pk}/"))
        self.assertIsNone(self.poll())

    def test_unknown_toast_status_refused(self) -> None:
        """The poll goes through hx_notify: a status main.js does not draw is refused (B2-6)."""
        with (
            mock.patch.object(notify, "notification", return_value=("x", "info")),
            self.assertRaisesMessage(ValueError, "Unknown notify status 'info'"),
        ):
            self.poll()

    def test_with_an_end(self) -> None:
        """A start and an end in the same poll make one toast."""
        self.poll()
        self.redeploy([self.alice.pk])
        stop = Operation.objects.create(
            kind=Operation.Kind.LAB_STOP,
            lab=make_lab(self.alice, self.host, "mine"),
            host=self.host,
            user=self.alice,
        )
        stop.finish(Operation.Status.SUCCEEDED)
        toast = self.poll()
        self.assertEqual(toast["status"], "warning")
        self.assertIn("redeploying dc-fabric", toast["message"])
        self.assertIn("mine: Stop lab done", toast["message"])
