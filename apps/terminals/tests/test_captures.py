"""Packet captures on a link end."""

import io
import os
import shutil
import tempfile
from datetime import timedelta

from django.core.files.base import ContentFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.daemonapi.tests.helpers import bearer
from apps.hosts.tests.helpers import enroll
from apps.labs.models import Lab, LabShare, Link, Node
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.operations.services.activity import operation_title
from apps.operations.services.deploy_files import daemon_payload
from apps.terminals.models import TerminalSession
from apps.terminals.services.captures import (
    PcapRefused,
    capture_blocker,
    open_capture,
    prune_pcaps,
    store_pcap,
)
from apps.terminals.services.relay import read_output
from apps.terminals.services.sessions import (
    TerminalRefused,
    end_session,
    open_session,
    request_close,
    timeout_reason,
)
from apps.terminals.tests.helpers import HTMX, TerminalTestCase

PCAP = b"\xd4\xc3\xb2\xa1" + b"\x00" * 60


class CaptureTestCase(TerminalTestCase):
    """The lab of ``TerminalTestCase`` with a link r1 e1-1 to app1 eth1, the pcaps in a
    folder of their own."""

    def setUp(self) -> None:
        """Add the link; keep the media files in a temporary folder."""
        super().setUp()
        self.link = Link.objects.create(
            lab=self.lab,
            a_node=self.r1,
            a_interface="e1-1",
            b_node=self.app1,
            b_interface="eth1",
        )
        self.media = tempfile.mkdtemp()
        self.captures = tempfile.mkdtemp()
        for folder in (self.media, self.captures):
            self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media, CAPTURE_ROOT=self.captures)
        override.enable()
        self.addCleanup(override.disable)

    def start(self, user=None, node=None, interface="e1-1", text_filter="icmp") -> TerminalSession:
        """Start a capture on r1 e1-1 (or ``node`` / ``interface``)."""
        return open_capture(self.lab, node or self.r1, interface, text_filter, user or self.user)

    def put_pcap(self, session, data=PCAP, host=None, length=None):
        """PUT ``data`` as the pcap of ``session``, as the daemon."""
        headers = bearer(host or self.host)
        return self.client.generic(
            "PUT",
            f"/daemon/v1/terminals/{session.pk}/pcap",
            data=data,
            content_type="application/vnd.tcpdump.pcap",
            headers={**headers, "Content-Length": str(len(data) if length is None else length)},
        )


class CaptureServiceTests(CaptureTestCase):
    """What a capture needs to start and what it queues for the daemon."""

    def test_start_queues_the_capture_job(self) -> None:
        """The job names the interface, the filter and the limits; the audit is titled."""
        session = self.start()
        payload = daemon_payload(self.terminal_job(session).payload)
        self.assertEqual(
            {k: payload[k] for k in ("method", "container", "interface", "filter", "max_bytes")},
            {
                "method": "capture",
                "container": "clab-dc-r1",
                "interface": "e1-1",
                "filter": "icmp",
                "max_bytes": 100 << 20,
            },
        )
        self.assertEqual(payload["max_seconds"], 11 * 60)
        self.assertNotIn("password", payload)
        self.assertTrue(session.is_capture)
        self.assertEqual(session.target, "r1 e1-1, filter icmp")
        self.assertEqual(operation_title(session.operation), "Capture on r1:e1-1")
        session.operation.refresh_from_db()
        self.assertIn("Capture started by alice on r1:e1-1 (filter icmp).", session.operation.log)

    def test_refusals(self) -> None:
        """Only a link end, a printable filter, within the limits, on a running node."""
        with self.assertRaisesMessage(TerminalRefused, "eth9 is not a link end of r1"):
            self.start(interface="eth9")
        # The rule of the daemon (a Linux interface name), with a clear message at the start.
        Link.objects.create(
            lab=self.lab,
            a_node=self.r1,
            a_interface="ge-0/0/1",
            b_node=self.app1,
            b_interface="eth2",
        )
        with self.assertRaisesMessage(TerminalRefused, "ge-0/0/1 cannot be captured"):
            self.start(interface="ge-0/0/1")
        with self.assertRaisesMessage(TerminalRefused, "plain text"):
            self.start(text_filter="icmp\n-w /etc/passwd")
        with self.assertRaisesMessage(TerminalRefused, "at most 500"):
            self.start(text_filter="x" * 501)
        self.start()
        self.start(node=self.app1, interface="eth1")
        with self.assertRaisesMessage(TerminalRefused, "You run 2 captures, the most at once"):
            self.start()
        Node.objects.filter(pk=self.r1.pk).update(runtime_state=Node.RuntimeState.EXITED)
        self.r1.refresh_from_db()
        self.assertEqual(capture_blocker(self.lab, self.r1), "r1 is not running.")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        self.assertIn("is not running: start it first", capture_blocker(self.lab, self.app1))

    @override_settings(CAPTURE_PER_HOST=1)
    def test_host_limit(self) -> None:
        """A host runs CAPTURE_PER_HOST captures at most, whoever started them."""
        self.start()
        bob = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=bob, access=LabShare.Access.WRITE)
        with self.assertRaisesMessage(TerminalRefused, "runs 1 captures, the most at once"):
            self.start(user=bob, node=self.app1, interface="eth1")

    @override_settings(TERMINAL_PER_USER=1)
    def test_captures_do_not_count_as_terminals(self) -> None:
        """A running capture leaves the terminal limit alone."""
        self.start()
        open_session(self.lab, self.r1, self.user)

    def test_timeout_is_its_longest_time_only(self) -> None:
        """No idle time, no browser rule: it stops at CAPTURE_MAX_MINUTES."""
        session = self.start()
        now = timezone.now()
        old = now - timedelta(minutes=9)
        TerminalSession.objects.filter(pk=session.pk).update(
            last_input_at=old, browser_seen_at=old, created_at=old
        )
        session.refresh_from_db()
        self.assertEqual(timeout_reason(session, now), "")
        TerminalSession.objects.filter(pk=session.pk).update(created_at=now - timedelta(minutes=11))
        session.refresh_from_db()
        self.assertEqual(timeout_reason(session, now), "ran 10 minutes, the longest a capture runs")


class PcapUploadTests(CaptureTestCase):
    """``PUT /daemon/v1/terminals/<id>/pcap``: the pcap at the end of the capture."""

    def test_pcap_is_kept_once(self) -> None:
        """Stored with its size, under CAPTURE_ROOT (never the served media) with a name that
        cannot be guessed; a second one is refused."""
        session = self.start()
        response = self.put_pcap(session)
        self.assertEqual(response.status_code, 200, response.content)
        session.refresh_from_db()
        self.assertEqual(session.pcap_size, len(PCAP))
        self.assertRegex(session.pcap.name, r"^dc-r1-e1-1-\d{8}-\d{6}-[A-Za-z0-9_-]{20,}\.pcap$")
        self.assertTrue(
            os.path.realpath(session.pcap.path).startswith(os.path.realpath(self.captures))
        )
        self.assertEqual(os.listdir(self.media), [])
        with self.assertRaises(ValueError):
            session.pcap.url  # noqa: B018 (no URL: only the view serves it)
        with session.pcap.open("rb") as stored:
            self.assertEqual(stored.read(), PCAP)
        # The same pcap sent again (its answer was lost): done, nothing stored twice.
        again = self.put_pcap(session)
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json()["already"])
        self.assertEqual(len(os.listdir(self.captures)), 1)
        # Another pcap for the same capture is refused.
        self.assertEqual(self.put_pcap(session, data=PCAP + b"more").status_code, 409)
        self.assertEqual(len(os.listdir(self.captures)), 1)

    def test_refusals(self) -> None:
        """Another host 404, a session over 409, too big 413, a cut body 400."""
        session = self.start()
        other = make_host("other-host")
        enroll(other)
        self.assertEqual(self.put_pcap(session, host=other).status_code, 404)
        with override_settings(CAPTURE_MAX_MB=1):
            # The daemon cuts the pcap within the limit: only a small margin over it.
            too_big = b"x" * ((1 << 20) + (65 << 10))
            self.assertEqual(self.put_pcap(session, data=too_big).status_code, 413)
        # A body cut short (the server reads less than its Content-Length).
        with self.assertRaisesMessage(PcapRefused, "The pcap was cut"):
            store_pcap(self.host, session.pk, io.BytesIO(PCAP), len(PCAP) + 10)
        terminal = open_session(self.lab, self.r1, self.user)
        self.assertEqual(self.put_pcap(terminal).status_code, 404)
        end_session(session, "closed by the user")
        TerminalSession.objects.filter(pk=session.pk).update(
            ended_at=timezone.now() - timedelta(minutes=11)
        )
        self.assertEqual(self.put_pcap(session).status_code, 409)

    def test_a_late_pcap_is_still_taken(self) -> None:
        """The daemon sends the pcap after tcpdump stopped: within 10 minutes of the end of the
        capture it is kept, and the audit says so."""
        session = self.start()
        end_session(session, "closed by the user")
        self.assertEqual(self.put_pcap(session).status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.pcap_size, len(PCAP))
        session.operation.refresh_from_db()
        self.assertIn(f"Pcap of {len(PCAP)} B received after the end.", session.operation.log)
        answer = read_output(session, 0, "ended", 0)
        self.assertTrue(answer["pcap"])

    def test_result_records_the_packets(self) -> None:
        """The job result gives tcpdump's count; the end writes it in the audit."""
        session = self.start()
        job = self.terminal_job(session)
        self.claim(job.pk)
        self.put_pcap(session)
        self.result(job.pk, reason="closed by the user", packets=340, pcap_bytes=len(PCAP))
        session.refresh_from_db()
        self.assertEqual((session.status, session.packets), (TerminalSession.Status.ENDED, 340))
        session.operation.refresh_from_db()
        self.assertIn(
            f"Capture on r1:e1-1 ended after 0 s: closed by the user (340 packets, pcap "
            f"{len(PCAP)} B).",
            session.operation.log,
        )

    def test_a_cut_pcap_is_in_the_audit(self) -> None:
        """A pcap cut at the largest size says so, with what tcpdump wrote."""
        session = self.start()
        job = self.terminal_job(session)
        self.claim(job.pk)
        self.put_pcap(session)
        self.result(
            job.pk,
            reason="the largest capture (100 MB) was reached",
            packets=9,
            pcap_bytes=len(PCAP),
            pcap_truncated=True,
            pcap_total_bytes=104900000,
        )
        session.operation.refresh_from_db()
        self.assertIn(
            "The pcap was cut at the last whole packet within 100 MB (tcpdump wrote 104900000 B).",
            session.operation.log,
        )

    def test_pcap_error_goes_to_the_audit(self) -> None:
        """A daemon that could not send its pcap says why."""
        session = self.start()
        job = self.terminal_job(session)
        self.claim(job.pk)
        self.result(job.pk, reason="tcpdump ended", pcap_error="no pcap was written")
        session.operation.refresh_from_db()
        self.assertIn("No pcap: no pcap was written.", session.operation.log)
        # The dialog stops waiting for the pcap and shows why.
        session.refresh_from_db()
        answer = read_output(session, 0, "ended", 0)
        self.assertEqual((answer["pcap"], answer["pcap_error"]), (False, "no pcap was written"))

    def test_a_capture_that_did_not_start_has_no_pcap(self) -> None:
        """A failed job (no such interface in the container): no pcap will come."""
        session = self.start()
        job = self.terminal_job(session)
        self.claim(job.pk)
        self.result(job.pk, status="failed", error="the container has no interface e1-1")
        session.refresh_from_db()
        self.assertEqual(session.pcap_error, "the capture did not start")

    def test_old_pcaps_are_pruned_and_deleted_with_their_session(self) -> None:
        """After CAPTURE_KEEP_DAYS the file goes, the session stays; a deleted session takes
        its file."""
        session = self.start()
        session.pcap.save("old.pcap", ContentFile(PCAP))
        end_session(session, "closed by the user")
        path = session.pcap.path
        self.assertEqual(prune_pcaps(), 0)
        TerminalSession.objects.filter(pk=session.pk).update(
            ended_at=timezone.now() - timedelta(days=8)
        )
        # The files go once the database change is committed.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(prune_pcaps(), 1)
        session.refresh_from_db()
        self.assertFalse(session.pcap)
        self.assertFalse(os.path.exists(path))
        other = self.start(node=self.app1, interface="eth1")
        other.pcap.save("other.pcap", ContentFile(PCAP))
        other_path = other.pcap.path
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            other.delete()
        self.assertTrue(os.path.exists(other_path))
        for callback in callbacks:
            callback()
        self.assertFalse(os.path.exists(other_path))


class CaptureViewTests(CaptureTestCase):
    """The dialog, the start, the download and the link panel."""

    def url(self) -> str:
        """The start URL of the lab."""
        return reverse("terminals:capture", args=[self.lab.pk])

    def test_dialog_and_start(self) -> None:
        """GET the filter dialog; POST starts it and answers its live dialog."""
        response = self.client.get(self.url(), {"node": self.r1.pk, "interface": "e1-1"}, **HTMX)
        self.assertContains(response, "Capture on r1 e1-1")
        self.assertContains(response, "after 10 minutes or 100 MB")
        response = self.client.post(
            self.url(), {"node": self.r1.pk, "interface": "e1-1", "filter": "icmp"}, **HTMX
        )
        self.assertEqual(response.status_code, 200)
        session = TerminalSession.objects.get(method=TerminalSession.Method.CAPTURE)
        self.assertContains(response, 'data-capture="1"')
        # The download comes with the box of the ended capture (EndedBoxTests).
        self.assertContains(response, reverse("terminals:ended", args=[session.token]))
        self.assertContains(response, "data-term-stop")
        self.assertNotContains(response, "data-term-paste")
        self.assertContains(response, "closing this dialog leaves it running")
        response = self.client.post(self.url(), {"node": self.r1.pk, "interface": "eth9"}, **HTMX)
        self.assertEqual(response["HX-Reswap"], "none")
        self.assertIn("is not a link end", response["HX-Trigger"])

    def test_write_access_starts_read_access_downloads(self) -> None:
        """A read-only user cannot start one but downloads the pcap; no access is a 404."""
        session = self.start()
        session.pcap.save("dc-r1-e1-1.pcap", ContentFile(PCAP))
        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        response = self.client.post(self.url(), {"node": self.r1.pk, "interface": "e1-1"}, **HTMX)
        self.assertEqual(response.status_code, 403)
        download = reverse("terminals:pcap", args=[self.lab.pk, session.pk])
        response = self.client.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), PCAP)
        self.assertIn('filename="dc-r1-e1-1', response["Content-Disposition"])
        self.client.force_login(make_user("stranger"))
        self.assertEqual(self.client.get(download).status_code, 404)
        self.client.force_login(self.user)
        # The file gone from the disk (a rolled back delete, a lost volume): 404, not 500.
        os.remove(session.pcap.path)
        self.assertEqual(self.client.get(download).status_code, 404)
        session.pcap.delete(save=True)
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_download_name_and_direct_dialog(self) -> None:
        """The download is named after the lab, the end and the start, not the stored name;
        the start dialog opened directly goes to the lab map."""
        session = self.start()
        session.pcap.save("stored-name-with-token.pcap", ContentFile(PCAP))
        response = self.client.get(reverse("terminals:pcap", args=[self.lab.pk, session.pk]))
        stamp = timezone.localtime(session.created_at).strftime("%Y%m%d-%H%M%S")
        self.assertIn(f'filename="dc-r1-e1-1-{stamp}.pcap"', response["Content-Disposition"])
        response = self.client.get(self.url(), {"node": self.r1.pk, "interface": "e1-1"})
        self.assertRedirects(
            response,
            reverse("labs:detail", args=[self.lab.pk]) + "?tab=map",
            fetch_redirect_response=False,
        )

    def test_input_and_resize_of_a_capture(self) -> None:
        """A capture is read-only: no input stored, no size recorded."""
        session = self.start()
        input_url = reverse("terminals:input", args=[session.token])
        response = self.client.post(input_url, {"data": "q"}, content_type="application/json")
        self.assertEqual(response.status_code, 409)
        resize_url = reverse("terminals:resize", args=[session.token])
        response = self.client.post(
            resize_url, {"cols": 200, "rows": 50}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 204)
        session.refresh_from_db()
        self.assertEqual((session.input_seq, session.cols), (0, 120))

    def test_link_panel(self) -> None:
        """A Capture button per end; a running one opens; the pcaps kept are listed."""
        panel_url = reverse("labs:map-panel", args=[self.lab.pk])
        device = {"link": f"link-{self.link.pk}"}
        panel = self.client.get(panel_url, device, **HTMX)
        self.assertContains(panel, 'data-action="capture"', count=2)
        self.assertContains(panel, 'data-end="r1:e1-1"')
        session = self.start()
        panel = self.client.get(panel_url, device, **HTMX)
        self.assertContains(panel, "Capturing")
        self.assertContains(panel, reverse("terminals:page", args=[session.token]))
        session.pcap.save("dc-r1-e1-1.pcap", ContentFile(PCAP))
        request_close(session, "closed by the user")
        end_session(session, "closed by the user")
        TerminalSession.objects.filter(pk=session.pk).update(packets=3)
        panel = self.client.get(panel_url, device, **HTMX)
        self.assertContains(panel, "3 packets")
        self.assertContains(panel, reverse("terminals:pcap", args=[self.lab.pk, session.pk]))
        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        panel = self.client.get(panel_url, device, **HTMX)
        self.assertNotContains(panel, 'data-action="capture"')
        self.assertContains(panel, 'data-action="capture-download"')


class OtherLabTests(CaptureTestCase):
    """A capture of another lab is not reached through this one."""

    def test_download_of_another_lab(self) -> None:
        """The session id of a lab is a 404 through another lab of the user."""
        session = self.start()
        session.pcap.save("x.pcap", ContentFile(PCAP))
        other = make_lab(self.user, self.host, name="other")
        url = reverse("terminals:pcap", args=[other.pk, session.pk])
        self.assertEqual(self.client.get(url).status_code, 404)


class EndedBoxTests(CaptureTestCase):
    """``GET /terminals/<token>/ended``: the box of a session that is over, drawn by the server
    (it was the finish and waitPcap of terminal.js before)."""

    def ended(self, session: TerminalSession, htmx: bool = True, **query):
        """GET the ended box of ``session``."""
        url = reverse("terminals:ended", args=[session.token])
        return self.client.get(url, query, **(HTMX if htmx else {}))

    def test_terminal_ended(self) -> None:
        """Why it ended (a sentence) and Reconnect, a POST of htmx in place of the panel."""
        session = open_session(self.lab, self.r1, self.user)
        end_session(session, "closed by the user")
        response = self.ended(session)
        self.assertContains(response, "Session ended")
        self.assertContains(response, "<p data-term-reason>Closed by the user.</p>", html=False)
        reopen = reverse("terminals:open", args=[self.lab.pk, self.r1.pk])
        self.assertContains(response, f'hx-post="{reopen}"')
        self.assertContains(response, 'hx-target="closest [data-terminal]"')
        self.assertNotContains(response, "hx-trigger")
        self.assertNotContains(response, "<html")

    def test_capture_waits_for_its_pcap(self) -> None:
        """A capture without its pcap yet: the box asks for itself every 3 s, then shows
        Download .pcap and the count of tcpdump (into the bar), and stops polling (286)."""
        session = self.start()
        end_session(session, "closed by the user")
        response = self.ended(session)
        self.assertContains(response, "The pcap arrives in a moment")
        self.assertContains(response, 'hx-trigger="every 3s"')
        self.assertEqual(self.ended(session, poll="1").status_code, 200)
        session.pcap.save("dc-r1-e1-1.pcap", ContentFile(PCAP))
        TerminalSession.objects.filter(pk=session.pk).update(packets=1)
        response = self.ended(session, poll="1")
        self.assertEqual(response.status_code, 286)
        self.assertContains(response, "Download .pcap", status_code=286)
        self.assertContains(
            response, reverse("terminals:pcap", args=[self.lab.pk, session.pk]), status_code=286
        )
        self.assertContains(
            response,
            f'id="term-count-{session.pk}" data-term-count hx-swap-oob="true">1 packet<',
            status_code=286,
        )
        self.assertNotContains(response, "hx-trigger", status_code=286)

    def test_capture_without_pcap(self) -> None:
        """A known error ends the wait; two minutes after the end, the box stops asking."""
        session = self.start()
        end_session(session, "closed by the user")
        TerminalSession.objects.filter(pk=session.pk).update(pcap_error="tcpdump wrote nothing")
        response = self.ended(session, poll="1")
        self.assertEqual(response.status_code, 286)
        self.assertContains(response, "No pcap: tcpdump wrote nothing.", status_code=286)
        TerminalSession.objects.filter(pk=session.pk).update(
            pcap_error="", ended_at=timezone.now() - timedelta(minutes=3)
        )
        response = self.ended(session, poll="1")
        self.assertContains(response, "has not arrived yet", status_code=286)

    def test_outside_htmx_and_other_users(self) -> None:
        """Opened directly: the terminal page; someone else's session: 404."""
        session = open_session(self.lab, self.r1, self.user)
        response = self.ended(session, htmx=False)
        self.assertRedirects(
            response,
            reverse("terminals:page", args=[session.token]),
            fetch_redirect_response=False,
        )
        self.client.force_login(make_user("mallory"))
        self.assertEqual(self.ended(session).status_code, 404)
