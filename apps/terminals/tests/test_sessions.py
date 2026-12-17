"""Web terminal sessions: open, relay, limits and end."""

import base64
import json
from datetime import timedelta
from unittest import mock

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.daemonapi.tests.helpers import post
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, Node
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.operations.models import Job, Operation
from apps.operations.services import active_operation
from apps.operations.services.activity import operation_title
from apps.operations.services.deploy_files import SEALED_PASSWORD, daemon_payload
from apps.terminals.models import TerminalChunk, TerminalSession
from apps.terminals.services import sessions
from apps.terminals.services.relay import read_output
from apps.terminals.services.sessions import (
    InputRefused,
    SessionEnded,
    TerminalRefused,
    add_input,
    enforce_limits,
    node_login,
    open_session,
    sweep_sessions,
)
from apps.terminals.tests.helpers import HTMX, TerminalTestCase, b64


class OpenTests(TerminalTestCase):
    """What a terminal needs to open, and what it queues for the daemon."""

    def test_open_queues_a_sealed_job_that_holds_nothing(self) -> None:
        """The job carries the login, its password sealed; the operation blocks no action."""
        session = open_session(self.lab, self.r1, self.user, 120, 30)
        self.assertEqual(session.status, TerminalSession.Status.PENDING)
        self.assertGreaterEqual(len(session.token), 43)
        job = self.terminal_job(session)
        self.assertEqual(job.type, Job.Type.TERMINAL_SESSION)
        self.assertNotIn("NokiaSrl1!", json.dumps(job.payload))
        self.assertIn(SEALED_PASSWORD, job.payload)
        payload = daemon_payload(job.payload)
        self.assertEqual(payload["password"], "NokiaSrl1!")
        self.assertEqual(
            {k: payload[k] for k in ("method", "lab", "node", "kind", "container", "address")},
            {
                "method": "ssh",
                "lab": "dc",
                "node": "r1",
                "kind": "nokia_srlinux",
                "container": "clab-dc-r1",
                "address": "172.20.20.3",
            },
        )
        self.assertEqual((payload["username"], payload["port"]), ("admin", 22))
        self.assertEqual((payload["cols"], payload["rows"]), (120, 30))
        self.assertEqual(session.operation.kind, Operation.Kind.TERMINAL)
        self.assertIsNone(active_operation(self.lab))
        self.assertEqual(operation_title(session.operation), "Terminal on r1")
        session.operation.refresh_from_db()
        self.assertIn(
            "Terminal opened by alice on r1 (admin@172.20.20.3:22)", session.operation.log
        )

    def test_app_gets_a_shell_in_its_container(self) -> None:
        """An app needs no login: docker exec in its container."""
        session = open_session(self.lab, self.app1, self.user)
        payload = daemon_payload(self.terminal_job(session).payload)
        self.assertEqual((payload["method"], payload["username"]), ("exec", ""))
        self.assertNotIn("password", payload)
        self.assertEqual(session.target, "container clab-dc-app1")

    def test_login_of_the_node(self) -> None:
        """Node credentials first, then the template credentials, then its hint."""
        self.assertEqual(node_login(self.r1), ("admin", "NokiaSrl1!"))
        self.router.credentials_username = "clab"
        self.router.credentials_password = "clab@123"
        self.router.save()
        self.r1.refresh_from_db()
        self.assertEqual(node_login(self.r1), ("clab", "clab@123"))
        self.r1.credentials_username = "ops"
        self.r1.credentials_password = "s3cret / x"
        self.assertEqual(node_login(self.r1), ("ops", "s3cret / x"))
        self.router.credentials_username = ""
        self.router.credentials_hint = "see the vendor guide"
        self.router.save()
        self.r1.credentials_username = ""
        self.r1.refresh_from_db()
        self.assertEqual(node_login(self.r1), ("", ""))
        with self.assertRaisesMessage(TerminalRefused, "No login is known for r1"):
            open_session(self.lab, self.r1, self.user)

    def test_refusals(self) -> None:
        """A stopped lab, a node not running, an offline host, a node off the management
        network, and the limits per user and per host."""
        Node.objects.filter(pk=self.r1.pk).update(runtime_state=Node.RuntimeState.EXITED)
        self.r1.refresh_from_db()
        with self.assertRaisesMessage(TerminalRefused, "r1 is not running"):
            open_session(self.lab, self.r1, self.user)
        Node.objects.filter(pk=self.r1.pk).update(
            runtime_state=Node.RuntimeState.RUNNING, mgmt_on=False
        )
        self.r1.refresh_from_db()
        with self.assertRaisesMessage(TerminalRefused, "not on the management network"):
            open_session(self.lab, self.r1, self.user)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        with self.assertRaisesMessage(TerminalRefused, "dc is not running"):
            open_session(self.lab, self.app1, self.user)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        self.lab.refresh_from_db()
        with self.assertRaisesMessage(TerminalRefused, "is offline"):
            open_session(self.lab, self.app1, self.user)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        self.lab.refresh_from_db()
        with override_settings(TERMINAL_PER_USER=2):
            open_session(self.lab, self.app1, self.user)
            open_session(self.lab, self.app1, self.user)
            with self.assertRaisesMessage(TerminalRefused, "You have 2 terminals open"):
                open_session(self.lab, self.app1, self.user)
        bob = make_user("bob")
        with (
            override_settings(TERMINAL_PER_HOST=2),
            self.assertRaisesMessage(TerminalRefused, "runs 2 terminals"),
        ):
            open_session(self.lab, self.app1, bob)
        with (
            override_settings(TERMINAL_PER_USER=0),
            self.assertRaisesMessage(TerminalRefused, "turned off"),
        ):
            open_session(self.lab, self.app1, bob)


class RelayTests(TerminalTestCase):
    """A whole session through the daemon API and the browser endpoints."""

    def url(self, name: str, session: TerminalSession) -> str:
        """Return ``terminals:<name>`` of ``session``."""
        return reverse(f"terminals:{name}", args=[session.token])

    def test_session_from_open_to_end(self) -> None:
        """Open, take, type, read, resize, close, end: the audit has no keystroke."""
        response = self.client.post(
            reverse("terminals:open", args=[self.lab.pk, self.r1.pk]), **HTMX
        )
        self.assertContains(response, "data-terminal")
        self.assertNotContains(response, "NokiaSrl1!")
        session = TerminalSession.objects.get()
        self.assertContains(response, self.url("output", session))

        job = self.next_job()
        self.assertEqual(job["type"], "terminal.session")
        self.assertEqual(job["payload"]["password"], "NokiaSrl1!")
        self.claim(job["id"])
        # Claimed, not listed yet: the poll names it.
        self.assertEqual(self.poll(), {"sessions": [], "unlisted": [session.pk]})
        item = {"id": session.pk, "input_seq": 0, "cols": 80, "rows": 24}
        self.assertEqual(self.poll(item), {"sessions": []})
        session.refresh_from_db()
        self.assertEqual(session.status, TerminalSession.Status.CONNECTING)

        # The shell opens and prints its banner.
        acks = self.output(
            {
                "id": session.pk,
                "seq": 1,
                "data": b64(b"Welcome\r\nA:admin@r1# "),
                "state": "open",
                "host_key": "SHA256:abc",
            }
        )
        self.assertEqual(acks, {"sessions": [{"id": session.pk, "seq": 1, "close": False}]})
        session.refresh_from_db()
        self.assertEqual((session.status, session.host_key), ("open", "SHA256:abc"))
        read = self.client.get(self.url("output", session), {"after": 0, "status": "connecting"})
        self.assertEqual(read.json()["status"], "open")
        self.assertEqual(base64.b64decode(read.json()["chunks"][0]), b"Welcome\r\nA:admin@r1# ")
        self.assertEqual(read.json()["seq"], 1)

        # The user types; the daemon gets it, then says it wrote it.
        typed = self.client.post(
            self.url("input", session), {"data": "show version\r"}, content_type="application/json"
        )
        self.assertEqual(typed.status_code, 204)
        news = self.poll(item)["sessions"]
        self.assertEqual(news[0]["input"], [{"seq": 1, "data": b64(b"show version\r")}])
        item["input_seq"] = 1
        self.assertEqual(self.poll(item), {"sessions": []})
        self.assertFalse(session.chunks.filter(direction=TerminalChunk.Direction.INPUT).exists())

        # A retried output call stores once.
        self.output({"id": session.pk, "seq": 2, "data": b64(b"version 25.7")})
        self.output({"id": session.pk, "seq": 2, "data": b64(b"version 25.7")})
        read = self.client.get(self.url("output", session), {"after": 1, "status": "open"})
        self.assertEqual([base64.b64decode(c) for c in read.json()["chunks"]], [b"version 25.7"])

        # Resize, then close.
        self.client.post(
            self.url("resize", session), {"cols": 132, "rows": 40}, content_type="application/json"
        )
        news = self.poll(item)["sessions"]
        self.assertEqual((news[0]["cols"], news[0]["rows"]), (132, 40))
        item.update(cols=132, rows=40)
        self.assertEqual(self.client.post(self.url("close", session)).status_code, 204)
        news = self.poll(item)["sessions"]
        self.assertEqual(news[0]["close"], True)
        self.assertEqual(news[0]["reason"], "closed by the user")
        self.result(job["id"], reason="the node ended the session", duration_seconds=75)

        session.refresh_from_db()
        self.assertEqual(session.status, TerminalSession.Status.ENDED)
        self.assertEqual(session.end_reason, "closed by the user")
        operation = Operation.objects.get(pk=session.operation_id)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertRegex(operation.summary, r"^\d+ s, closed by the user$")
        self.assertRegex(operation_title(operation), r"^Terminal on r1, \d+ s, closed by the user$")
        self.assertNotIn("show version", operation.log)
        self.assertIn("Terminal on r1 ended after", operation.log)
        self.assertNotIn(SEALED_PASSWORD, Job.objects.get(pk=job["id"]).payload)
        read = self.client.get(self.url("output", session), {"after": 2, "status": "open"})
        self.assertEqual(
            (read.json()["status"], read.json()["reason"]), ("ended", "closed by the user")
        )
        ended = self.client.post(
            self.url("input", session), {"data": "x"}, content_type="application/json"
        )
        self.assertEqual(ended.status_code, 409)

    def test_failed_sign_in(self) -> None:
        """The daemon cannot sign in: the session ends with its reason, the operation fails."""
        session = open_session(self.lab, self.r1, self.user)
        job = self.next_job()
        self.claim(job["id"])
        self.result(job["id"], "failed", 'r1 refused the login "admin": check the credentials')
        session.refresh_from_db()
        self.assertEqual(session.status, TerminalSession.Status.ENDED)
        self.assertIn("refused the login", session.end_reason)
        self.assertEqual(Operation.objects.get(pk=session.operation_id).status, "failed")

    def test_close_before_the_daemon_takes_it(self) -> None:
        """Closed while pending: ended at once, the job never handed out."""
        session = open_session(self.lab, self.r1, self.user)
        self.client.post(self.url("close", session))
        session.refresh_from_db()
        self.assertEqual(session.status, TerminalSession.Status.ENDED)
        self.assertEqual(get_status(self), 204)
        self.assertEqual(self.terminal_job(session).status, Job.Status.EXPIRED)

    def test_sessions_of_other_hosts_are_not_given(self) -> None:
        """An id the daemon does not own is "over", with nothing of the session."""
        other = make_host("lab-host-2")
        lab = make_lab(self.user, other, name="other")
        node = make_node(lab, self.router, "x1")
        session = TerminalSession.objects.create(
            lab=lab,
            node=node,
            host=other,
            user=self.user,
            method="ssh",
            browser_seen_at=timezone.now(),
            last_input_at=timezone.now(),
        )
        news = self.poll({"id": session.pk, "input_seq": 0, "cols": 80, "rows": 24})
        self.assertEqual(
            news["sessions"],
            [
                {
                    "id": session.pk,
                    "input": [],
                    "cols": 80,
                    "rows": 24,
                    "close": True,
                    "reason": "the session is over",
                }
            ],
        )
        acks = self.output({"id": session.pk, "seq": 1, "data": b64(b"x")})
        self.assertEqual(acks["sessions"][0]["close"], True)
        self.assertFalse(TerminalChunk.objects.exists())

    def test_bad_bodies(self) -> None:
        """The relay calls refuse what they cannot read."""
        for path, body in (
            ("terminals/poll", {"wait": 99}),
            ("terminals/poll", {"sessions": [{"id": "x"}]}),
            ("terminals/output", {"sessions": [{"id": 1, "seq": 1, "data": "%%%"}]}),
            ("terminals/output", {"sessions": [{"id": 1, "data": b64(b"x")}]}),
            ("terminals/output", {"sessions": [{"id": 1, "state": "weird"}]}),
        ):
            response = post(self.client, path, body, self.host)
            self.assertEqual(response.status_code, 400, (path, body))


def get_status(case) -> int:
    """Return the status of the job long-poll of the host (204: nothing to run)."""
    from apps.daemonapi.tests.helpers import get

    return get(case.client, "jobs/next?wait=0", case.host).status_code


class LimitTests(TerminalTestCase):
    """Timeouts, buffers and caps."""

    def open(self) -> TerminalSession:
        """Open a terminal on r1 and have the daemon take and list it."""
        session = open_session(self.lab, self.r1, self.user)
        job = self.next_job()
        self.claim(job["id"])
        self.poll({"id": session.pk, "input_seq": 0, "cols": 80, "rows": 24})
        session.refresh_from_db()
        return session

    def test_idle_and_browser_gone_close(self) -> None:
        """No keystroke for 15 min, or no browser call for 45 s: closing, then the daemon ends."""
        session = self.open()
        old = timezone.now() - timedelta(minutes=16)
        TerminalSession.objects.filter(pk=session.pk).update(last_input_at=old)
        session.refresh_from_db()
        enforce_limits(session)
        self.assertEqual((session.status, session.end_reason), ("closing", "idle for 15 minutes"))

        other = self.open()
        TerminalSession.objects.filter(pk=other.pk).update(
            browser_seen_at=timezone.now() - timedelta(minutes=2)
        )
        self.assertEqual(sweep_sessions(), 1)
        other.refresh_from_db()
        self.assertEqual((other.status, other.end_reason), ("closing", "the browser left"))
        # The daemon does not end it within 30 s: NetStudio ends it.
        TerminalSession.objects.filter(pk=other.pk).update(
            closing_at=timezone.now() - timedelta(minutes=1)
        )
        sweep_sessions()
        other.refresh_from_db()
        self.assertEqual(other.status, TerminalSession.Status.ENDED)

    @override_settings(TERMINAL_MAX_MINUTES=60)
    def test_longest_session(self) -> None:
        """A session open for longer than TERMINAL_MAX_MINUTES closes."""
        session = self.open()
        TerminalSession.objects.filter(pk=session.pk).update(
            created_at=timezone.now() - timedelta(minutes=61)
        )
        session.refresh_from_db()
        enforce_limits(session)
        self.assertEqual(session.end_reason, "open for 1 hour, the longest a terminal stays open")

    def test_daemon_gone_and_never_taken(self) -> None:
        """No daemon poll lists it for 30 s: ended; pending for a minute: ended, failed."""
        session = self.open()
        TerminalSession.objects.filter(pk=session.pk).update(
            daemon_seen_at=timezone.now() - timedelta(minutes=1)
        )
        sweep_sessions()
        session.refresh_from_db()
        self.assertEqual(session.status, TerminalSession.Status.ENDED)
        self.assertIn("no longer runs the terminal", session.end_reason)

        pending = open_session(self.lab, self.r1, self.user)
        TerminalSession.objects.filter(pk=pending.pk).update(
            created_at=timezone.now() - timedelta(minutes=2)
        )
        sweep_sessions()
        pending.refresh_from_db()
        self.assertIn("did not take the terminal", pending.end_reason)
        self.assertEqual(Operation.objects.get(pk=pending.operation_id).status, "failed")

    def test_input_bounds(self) -> None:
        """At most 8 KB a call and 64 KB waiting for the daemon."""
        session = self.open()
        with self.assertRaises(InputRefused):
            add_input(session, b"x" * (sessions.MAX_INPUT_BYTES + 1))
        for _ in range(sessions.MAX_PENDING_INPUT // sessions.MAX_INPUT_BYTES):
            add_input(session, b"x" * sessions.MAX_INPUT_BYTES)
        with self.assertRaises(InputRefused):
            add_input(session, b"y")
        response = self.client.post(
            reverse("terminals:input", args=[session.token]),
            {"data": "y"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 429)
        sessions.request_close(session, "closed by the user")
        with self.assertRaises(SessionEnded):
            add_input(session, b"z")

    @override_settings(TERMINAL_OUTPUT_KEPT_KB=1)
    def test_output_kept_is_bounded(self) -> None:
        """Beyond TERMINAL_OUTPUT_KEPT_KB the oldest output goes; a reader behind is told."""
        session = self.open()
        for seq in range(1, 11):
            self.output({"id": session.pk, "seq": seq, "data": b64(bytes([64 + seq]) * 300)})
        session.refresh_from_db()
        self.assertLessEqual(session.output_kept_bytes, 1024)
        self.assertGreater(session.output_first_seq, 1)
        kept = session.chunks.filter(direction=TerminalChunk.Direction.OUTPUT)
        self.assertEqual(kept.count(), session.output_seq - session.output_first_seq + 1)
        answer = read_output(session, 0, "open", 0)
        self.assertTrue(answer["skipped"])
        self.assertEqual(answer["seq"], 10)

    @override_settings(API_WAITS_TOTAL=0)
    def test_wait_cap_answers_at_once(self) -> None:
        """Over the cap of waits the read does not wait: ``busy``, the page polls."""
        session = self.open()
        answer = read_output(session, 0, "connecting", 10)
        self.assertTrue(answer["busy"])

    def test_wait_ends_on_output(self) -> None:
        """A read that waits answers once output came (read again every second at most)."""
        session = self.open()
        answer = read_output(session, 0, "connecting", 1)
        self.assertEqual((answer["chunks"], answer["status"]), ([], "connecting"))


class AccessTests(TerminalTestCase):
    """Who gets a terminal: write access only, the session bound to its user."""

    def test_read_only_and_viewers_get_none(self) -> None:
        """A read-only share and a Viewer get 403; no access, 404; nothing is opened."""
        url = reverse("terminals:open", args=[self.lab.pk, self.r1.pk])
        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        viewer = make_user("viewer", Role.VIEWER)
        LabShare.objects.create(lab=self.lab, user=viewer, access=LabShare.Access.WRITE)
        stranger = make_user("stranger")
        for user, status in ((reader, 403), (viewer, 403), (stranger, 404)):
            client = Client()
            client.force_login(user)
            self.assertEqual(client.post(url, **HTMX).status_code, status, user)
        self.assertFalse(TerminalSession.objects.exists())
        self.assertEqual(Client().post(url).status_code, 302)

    def test_session_is_its_users(self) -> None:
        """Another user, even an administrator, cannot read or type in it; a share made
        read-only closes it."""
        session = open_session(self.lab, self.r1, self.user)
        admin = make_user("root", Role.ADMINISTRATOR)
        client = Client()
        client.force_login(admin)
        for name in ("page", "output"):
            url = reverse(f"terminals:{name}", args=[session.token])
            self.assertEqual(client.get(url).status_code, 404)
        url = reverse("terminals:input", args=[session.token])
        self.assertEqual(
            client.post(url, {"data": "x"}, content_type="application/json").status_code, 404
        )
        bob = make_user("bob")
        share = LabShare.objects.create(lab=self.lab, user=bob, access=LabShare.Access.WRITE)
        bobs = open_session(self.lab, self.r1, bob)
        share.access = LabShare.Access.READ
        share.save()
        client.force_login(bob)
        self.assertEqual(
            client.get(reverse("terminals:output", args=[bobs.token])).status_code, 403
        )
        bobs.refresh_from_db()
        self.assertEqual(bobs.status, TerminalSession.Status.ENDED)
        self.assertEqual(bobs.end_reason, "write access on the lab was removed")

    def test_csrf_is_checked(self) -> None:
        """The browser POSTs need the CSRF token."""
        session = open_session(self.lab, self.r1, self.user)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        url = reverse("terminals:input", args=[session.token])
        self.assertEqual(
            client.post(url, {"data": "x"}, content_type="application/json").status_code, 403
        )
        self.assertEqual(
            client.post(reverse("terminals:close", args=[session.token])).status_code, 403
        )

    def test_refusal_is_a_toast(self) -> None:
        """A terminal that cannot open answers a toast, nothing swapped."""
        Node.objects.filter(pk=self.r1.pk).update(runtime_state=Node.RuntimeState.EXITED)
        response = self.client.post(
            reverse("terminals:open", args=[self.lab.pk, self.r1.pk]), **HTMX
        )
        self.assertEqual(response["HX-Reswap"], "none")
        self.assertIn("r1 is not running", response["HX-Trigger"])


class RateLimitTests(TerminalTestCase):
    """The relay and the browser calls have their own per-minute limits."""

    def setUp(self) -> None:
        """Stop the clock of the limits: a minute that ends during a test starts a new count."""
        super().setUp()
        clock = mock.patch("apps.daemonapi.services.ratelimit.time")
        clock.start().time.return_value = 1_000_030.0
        self.addCleanup(clock.stop)

    @override_settings(DAEMON_RATE_LIMIT_TERMINAL=2, DAEMON_RATE_LIMIT_PER_HOST=100)
    def test_daemon_relay_limit(self) -> None:
        """The relay counts apart from the other daemon calls."""
        from django.core.cache import cache

        cache.clear()
        codes = [
            post(self.client, "terminals/poll", {"wait": 0}, self.host).status_code
            for _ in range(3)
        ]
        self.assertEqual(codes, [200, 200, 429])
        self.assertNotEqual(post(self.client, "heartbeat", {}, self.host).status_code, 429)

    @override_settings(TERMINAL_RATE_LIMIT_PER_USER=1)
    def test_browser_limit(self) -> None:
        """Over TERMINAL_RATE_LIMIT_PER_USER a call gets 429."""
        from django.core.cache import cache

        cache.clear()
        session = open_session(self.lab, self.r1, self.user)
        url = reverse("terminals:resize", args=[session.token])
        codes = [
            self.client.post(
                url, {"cols": 90, "rows": 30}, content_type="application/json"
            ).status_code
            for _ in range(2)
        ]
        self.assertEqual(codes, [204, 429])


class ReviewTests(TerminalTestCase):
    """What the review of 2026-11-03 found: no spin, the lab stops, bounds, cleanup."""

    def open(self) -> TerminalSession:
        """Open a terminal on r1, taken and listed by the daemon."""
        session = open_session(self.lab, self.r1, self.user)
        self.claim(self.next_job()["id"])
        self.poll({"id": session.pk, "input_seq": 0, "cols": 80, "rows": 24})
        session.refresh_from_db()
        return session

    def test_unacknowledged_input_is_not_news_again_at_once(self) -> None:
        """A daemon whose node does not read polls again at once: the same chunks wait."""
        session = self.open()
        add_input(session, b"ls\r")
        item = {"id": session.pk, "input_seq": 0, "cols": 80, "rows": 24}
        self.assertEqual(len(self.poll(item)["sessions"]), 1)
        self.assertEqual(self.poll(item), {"sessions": []})
        add_input(session, b"pwd\r")
        news = self.poll(item)["sessions"]
        self.assertEqual([c["seq"] for c in news[0]["input"]], [1, 2])
        TerminalSession.objects.filter(pk=session.pk).update(
            input_given_at=timezone.now() - timedelta(seconds=2)
        )
        self.assertEqual(len(self.poll(item)["sessions"]), 1)

    def test_lab_stop_and_node_restart_close_the_terminal(self) -> None:
        """A stop of the lab, a restart of the node, a node that stops: the terminal closes."""
        item = lambda s: {"id": s.pk, "input_seq": 0, "cols": 80, "rows": 24}  # noqa: E731
        session = self.open()
        operation = Operation.objects.create(
            kind=Operation.Kind.NODE_RESTART,
            lab=self.lab,
            host=self.host,
            status=Operation.Status.RUNNING,
            options={"node": "r1"},
        )
        news = self.poll(item(session))["sessions"]
        self.assertEqual((news[0]["close"], news[0]["reason"]), (True, "r1 is restarting"))
        operation.finish(Operation.Status.SUCCEEDED)

        other = open_session(self.lab, self.app1, self.user)
        self.claim(self.next_job()["id"])
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPING)
        news = self.poll(item(other))["sessions"]
        self.assertEqual(news[0]["reason"], "dc is stopping")

        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        third = open_session(self.lab, self.app1, make_user("carol"))
        Node.objects.filter(pk=self.app1.pk).update(runtime_state=Node.RuntimeState.EXITED)
        sweep_sessions()
        third.refresh_from_db()
        self.assertEqual((third.status, third.end_reason), ("ended", "app1 is exited"))

    @override_settings(API_WAITS_TOTAL=0)
    def test_daemon_poll_without_a_thread_answers_busy(self) -> None:
        """The daemon poll is in the shared pool of long waits: over it, at once, busy."""
        session = self.open()
        answer = self.poll({"id": session.pk, "input_seq": 0, "cols": 80, "rows": 24}, wait=10)
        self.assertEqual(answer, {"sessions": [], "busy": True})

    def test_non_finite_values_are_refused(self) -> None:
        """inf, nan or negative numbers in a read, a resize with 1e999: 400, not 500."""
        session = self.open()
        url = reverse("terminals:output", args=[session.token])
        for query in (
            {"after": "inf"},
            {"after": "nan"},
            {"after": "-1"},
            {"wait": "inf"},
            {"wait": "nan"},
            {"after": "1.5"},
        ):
            self.assertEqual(self.client.get(url, query).status_code, 400, query)
        resize = reverse("terminals:resize", args=[session.token])
        for body in ('{"cols": 1e999, "rows": 24}', '{"cols": "80", "rows": 24}', "{}"):
            response = self.client.post(resize, body, content_type="application/json")
            self.assertEqual(response.status_code, 400, body)

    def test_resume_after_a_reload(self) -> None:
        """A reloaded page gets the dialog of a live session, 204 once it is over."""
        session = self.open()
        url = reverse("terminals:page", args=[session.token])
        self.assertContains(self.client.get(url, {"resume": 1}, **HTMX), "data-terminal")
        sessions.request_close(session, "closed by the user")
        sessions.end_session(session, "closed by the user")
        self.assertEqual(self.client.get(url, {"resume": 1}, **HTMX).status_code, 204)

    def test_deleted_node_ends_the_audit_and_the_password(self) -> None:
        """A session deleted with its node: the operation ends, the job forgets the password."""
        session = self.open()
        operation_id = session.operation_id
        self.r1.delete()
        operation = Operation.objects.get(pk=operation_id)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertNotIn(SEALED_PASSWORD, operation.jobs.get().payload)

    def test_old_sessions_are_purged(self) -> None:
        """Ended sessions older than TERMINAL_RETENTION_DAYS go; their operation stays."""
        session = self.open()
        sessions.end_session(session, "closed by the user")
        TerminalSession.objects.filter(pk=session.pk).update(
            ended_at=timezone.now() - timedelta(days=31)
        )
        sweep_sessions()
        self.assertFalse(TerminalSession.objects.filter(pk=session.pk).exists())
        self.assertTrue(Operation.objects.filter(pk=session.operation_id).exists())

    @override_settings(DAEMON_RATE_LIMIT_TERMINAL=2)
    def test_refused_relay_calls_are_not_counted(self) -> None:
        """A relay call over the limit does not add to the count of the window."""
        from django.core.cache import cache

        from apps.daemonapi.services import ratelimit

        cache.clear()
        codes = [
            post(self.client, "terminals/poll", {"wait": 0}, self.host).status_code
            for _ in range(4)
        ]
        self.assertEqual(codes, [200, 200, 429, 429])
        import time as clock

        key = ratelimit._key(ratelimit.TERMINAL_HOST, str(self.host.pk), clock.time())
        self.assertEqual(cache.get(key), 2)


class StateBadgeTests(TerminalTestCase):
    """The label and badge of each state come from the server: in each read and in the bar of
    the panel (it was the STATES of terminal.js before)."""

    def test_every_status_has_a_label(self) -> None:
        """Each status reads with its label and badge; open says Connected."""
        session = open_session(self.lab, self.r1, self.user)
        expected = {
            "pending": ("Waiting for the daemon", "badge--gray"),
            "connecting": ("Connecting", "badge--amber"),
            "open": ("Connected", "badge--green"),
            "closing": ("Closing", "badge--amber"),
            "ended": ("Ended", "badge--rose"),
        }
        for status, (label, badge) in expected.items():
            TerminalSession.objects.filter(pk=session.pk).update(status=status)
            answer = read_output(session, 0, status, 0)
            self.assertEqual((answer["state_label"], answer["badge"]), (label, badge), status)

    def test_the_panel_starts_with_the_label_of_its_state(self) -> None:
        """The dialog draws the badge of the session state before the first read."""
        response = self.client.post(
            reverse("terminals:open", args=[self.lab.pk, self.r1.pk]), **HTMX
        )
        self.assertContains(
            response, '<span class="badge--gray" data-term-state>Waiting for the daemon</span>'
        )
        session = TerminalSession.objects.get(node=self.r1)
        self.assertContains(response, f'data-ended-url="/terminals/{session.token}/ended"')
