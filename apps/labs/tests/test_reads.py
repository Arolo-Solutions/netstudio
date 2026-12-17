"""The log of a member and the files of its volume."""

import base64
import json

from django.urls import reverse

from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, Node, NodeVolume
from apps.labs.tests.helpers import HTMX
from apps.labs.tests.test_provision_panel import PanelTests
from apps.operations.models import Job, Operation
from apps.operations.services import finish_job, reads
from apps.operations.services.deploy_files import daemon_payload
from apps.operations.services.jobs import claim_job


def run(operation: Operation, result: dict | None = None, error: str = "") -> Job:
    """Claim the job of ``operation`` as its daemon and post its result."""
    job = operation.jobs.get()
    claim_job(job.host, job.pk)
    status = Job.Status.FAILED if error else Job.Status.SUCCEEDED
    return finish_job(job.host, job.pk, status, result or {}, error)


class ReadCase(PanelTests):
    """A running lab with the instance ``tool1`` whose members have volumes on the host."""

    def setUp(self) -> None:
        """The volumes are on the host."""
        from django.utils import timezone

        super().setUp()
        self.lab.refresh_from_db()
        NodeVolume.objects.filter(node__lab=self.lab).update(created_on_host_at=timezone.now())
        self.member = self.instance.members.get(stack_member="tool")
        self.volume = NodeVolume.objects.filter(node=self.member).first()

    def url(self, name: str) -> str:
        """The URL of a read view."""
        return reverse(f"labs:{name}", args=[self.lab.pk])

    def node_panel(self):
        """The map panel of the member that has the volume: Logs and Files are there."""
        volume = NodeVolume.objects.filter(node__lab=self.lab).first()
        return self.client.get(self.url("map-panel"), {"device": f"node-{volume.node_id}"}, **HTMX)


class LogsServiceTests(ReadCase):
    """The log request and what travels to the daemon."""

    def test_request_is_sealed_and_masks_the_secrets(self) -> None:
        """The values to hide go to the daemon only, never in the stored job."""
        secret = next(iter(self.instance.get_secrets().values()))
        operation = reads.request_logs(self.lab, self.member, self.owner, 200)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.CONTAINER_LOGS)
        stored = json.dumps(job.payload)
        for value in (secret, self.password):
            self.assertNotIn(value, stored)
        opened = daemon_payload(job.payload)
        self.assertEqual((opened["lab"], opened["node"], opened["lines"]), ("lab1", "tool1", 200))
        self.assertIn(secret, opened["mask"])
        self.assertIn(self.password, opened["mask"])
        self.assertEqual(operation.kind, Operation.Kind.CONTAINER_LOGS)

    def test_does_not_hold_the_lab_nor_show_in_the_activity(self) -> None:
        """A running reading blocks nothing and is not listed."""
        from apps.operations.services.activity import lab_operations
        from apps.operations.services.labs import active_operation

        reads.request_logs(self.lab, self.member, self.owner)
        self.assertIsNone(active_operation(self.lab))
        self.assertFalse(lab_operations(self.lab).filter(kind=Operation.Kind.CONTAINER_LOGS))

    def test_refusals(self) -> None:
        """No write access, a stopped lab, an offline host, a bad line count, another lab's node."""
        with self.assertRaises(Exception) as context:
            reads.request_logs(self.lab, self.member, self.reader)
        self.assertEqual(type(context.exception).__name__, "PermissionDenied")
        with self.assertRaisesMessage(reads.ReadRefused, "Ask for"):
            reads.request_logs(self.lab, self.member, self.owner, 7)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.lab.refresh_from_db()
        with self.assertRaisesMessage(reads.ReadRefused, "no container to read"):
            reads.request_logs(self.lab, self.member, self.owner)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.refresh_from_db()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        with self.assertRaisesMessage(reads.ReadRefused, "offline"):
            reads.request_logs(self.lab, self.member, self.owner)


class LogsViewTests(ReadCase):
    """The dialog and its polling."""

    def test_dialog_then_result(self) -> None:
        """The dialog starts the read; waiting shows a poll; the text shows when done."""
        dialog = self.client.get(self.url("logs"), {"node": self.member.pk}, **HTMX)
        self.assertContains(dialog, 'id="m-logs"')
        self.assertContains(dialog, "Logs of tool1")
        started = self.client.post(
            self.url("logs"), {"node": self.member.pk, "lines": "50"}, **HTMX
        )
        self.assertContains(started, "Waiting for the daemon")
        operation = Operation.objects.get(kind=Operation.Kind.CONTAINER_LOGS)
        self.assertContains(started, f"?op={operation.pk}")
        run(operation, {"node": "tool1", "lines": 2, "truncated": False, "text": "a\nb ***\n"})
        done = self.client.get(self.url("logs"), {"op": operation.pk}, **HTMX)
        self.assertContains(done, 'id="logs-text"')
        self.assertContains(done, "b ***")
        self.assertContains(done, 'data-action="logs-refresh"')

    def test_failure_is_shown(self) -> None:
        """A job that failed says why."""
        self.client.post(self.url("logs"), {"node": self.member.pk, "lines": "50"}, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.CONTAINER_LOGS)
        run(operation, error="node tool1 of lab lab1 has no container on the host")
        done = self.client.get(self.url("logs"), {"op": operation.pk}, **HTMX)
        self.assertContains(done, "no container on the host")

    def test_reader_and_strangers(self) -> None:
        """Read access is not enough; another user cannot poll someone else's request."""
        self.client.post(self.url("logs"), {"node": self.member.pk, "lines": "50"}, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.CONTAINER_LOGS)
        self.client.force_login(self.reader)
        self.assertEqual(
            self.client.get(self.url("logs"), {"node": self.member.pk}, **HTMX).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.url("logs"), {"node": self.member.pk, "lines": "50"}).status_code,
            403,
        )
        LabShare.objects.filter(user=self.reader).update(access=LabShare.Access.WRITE)
        self.assertEqual(
            self.client.get(self.url("logs"), {"op": operation.pk}, **HTMX).status_code,
            404,
            "a request belongs to the user who made it",
        )

    def test_refused_request_says_why(self) -> None:
        """A stopped lab: the fragment gives the reason."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        response = self.client.post(
            self.url("logs"), {"node": self.member.pk, "lines": "50"}, **HTMX
        )
        self.assertContains(response, "no container to read")

    def test_node_of_another_lab_is_404(self) -> None:
        """A node id that is not of this lab."""
        self.assertEqual(
            self.client.get(self.url("logs"), {"node": 999999}, **HTMX).status_code, 404
        )

    def test_panel_buttons(self) -> None:
        """The panel of a member offers Logs and the files of its volume; the instance panel
        no longer repeats them."""
        self.assertNotContains(self.panel(), 'data-action="map-logs"')
        page = self.node_panel()
        self.assertContains(page, 'data-action="map-logs"')
        self.assertContains(page, 'data-action="map-volume"')
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        # A stopped lab keeps the button, greyed out with the reason.
        self.assertContains(self.node_panel(), "The logs are read from the running containers")
        self.client.force_login(self.reader)
        self.assertNotContains(self.node_panel(), 'data-action="map-logs"')


class VolumeTests(ReadCase):
    """Listing and reading the files of a volume."""

    def start(self, path: str = "/", action: str = "list"):
        """Post a request for ``path`` of the volume."""
        return self.client.post(
            self.url("volume-files"),
            {"volume": self.volume.pk, "path": path, "action": action},
            **HTMX,
        )

    def test_listing_flow(self) -> None:
        """The dialog, the request, the entries with folders as links and files with Get."""
        dialog = self.client.get(self.url("volume-files"), {"volume": self.volume.pk}, **HTMX)
        self.assertContains(dialog, 'id="m-volume"')
        self.assertContains(self.start(), "Waiting for the daemon")
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.VOLUME_LIST)
        self.assertEqual(job.payload, {"volume": self.volume.docker_name, "path": "/"})
        run(
            operation,
            {
                "path": "/conf",
                "entries": [
                    {"name": "sub", "type": "dir", "size": 0, "mtime": "2026-11-04T08:00:00Z"},
                    {"name": "app.yml", "type": "file", "size": 5, "mtime": "2026-11-04T08:00:00Z"},
                ],
                "truncated": False,
            },
        )
        page = self.client.get(self.url("volume-files"), {"op": operation.pk}, **HTMX)
        self.assertContains(page, "sub/")
        self.assertContains(page, 'data-action="volume-read"')
        self.assertContains(page, "/conf/app.yml")
        self.assertContains(page, 'data-action="volume-up"')

    def test_file_download_once(self) -> None:
        """A finished read is sent once, then gone; the content is wiped from the result."""
        self.start("/data.bin", "file")
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        self.assertEqual(operation.jobs.get().type, Job.Type.VOLUME_READ)
        content = base64.b64encode(b"\x00\x01hello").decode()
        job = run(operation, {"path": "/conf/data.bin", "size": 7, "content": content})
        page = self.client.get(self.url("volume-files"), {"op": operation.pk}, **HTMX)
        self.assertContains(page, 'data-action="volume-download"')
        self.assertNotContains(page, content, msg_prefix="the bytes are not in the page")
        first = self.client.get(self.url("volume-download"), {"op": operation.pk})
        self.assertEqual(first.content, b"\x00\x01hello")
        self.assertIn('filename="data.bin"', first["Content-Disposition"])
        self.assertEqual(first["Cache-Control"], "no-store")
        job.refresh_from_db()
        self.assertEqual(job.result["content"], "")
        second = self.client.get(self.url("volume-download"), {"op": operation.pk})
        self.assertEqual(second.status_code, 404)

    def test_old_unread_file_is_not_served(self) -> None:
        """A file nobody took for ten minutes is wiped, not served."""
        from datetime import timedelta

        from django.utils import timezone

        self.start("/data.bin", "file")
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        content = base64.b64encode(b"x").decode()
        job = run(operation, {"path": "/data.bin", "size": 1, "content": content})
        Job.objects.filter(pk=job.pk).update(finished_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual(
            self.client.get(self.url("volume-download"), {"op": operation.pk}).status_code, 404
        )
        job.refresh_from_db()
        self.assertEqual(job.result["content"], "")

    def test_paths_and_volumes_are_checked_here_too(self) -> None:
        """No .., a path that starts with /, a volume of another lab or not on the host."""
        for path in ["../etc", "conf", "/a/../b", "/" + "x" * 600]:
            self.assertContains(self.start(path), "path")
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.VOLUME_BROWSE).exists())
        NodeVolume.objects.filter(pk=self.volume.pk).update(created_on_host_at=None)
        self.assertContains(self.start(), "not on the host")
        response = self.client.post(
            self.url("volume-files"), {"volume": 999999, "path": "/", "action": "list"}, **HTMX
        )
        self.assertContains(response, "not on the host")

    def test_write_access_is_needed(self) -> None:
        """A reader gets 403 on every volume view."""
        self.start("/x", "file")
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        run(operation, {"path": "/x", "size": 1, "content": base64.b64encode(b"x").decode()})
        self.client.force_login(self.reader)
        for method, name, data in [
            ("get", "volume-files", {"volume": self.volume.pk}),
            ("post", "volume-files", {"volume": self.volume.pk, "path": "/"}),
            ("get", "volume-download", {"op": operation.pk}),
        ]:
            response = getattr(self.client, method)(self.url(name), data, **HTMX)
            self.assertEqual(response.status_code, 403, name)

    def test_the_download_belongs_to_the_requester(self) -> None:
        """Another user with write access cannot take someone else's file."""
        self.start("/x", "file")
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        run(operation, {"path": "/x", "size": 1, "content": base64.b64encode(b"x").decode()})
        LabShare.objects.filter(user=self.reader).update(access=LabShare.Access.WRITE)
        self.client.force_login(self.reader)
        self.assertEqual(
            self.client.get(self.url("volume-download"), {"op": operation.pk}).status_code, 404
        )

    def test_member_without_a_volume_on_the_host_shows_no_button(self) -> None:
        """A volume not created yet has no Files button."""
        NodeVolume.objects.filter(node__lab=self.lab).update(created_on_host_at=None)
        self.assertNotContains(self.node_panel(), 'data-action="map-volume"')
        self.assertIsInstance(Node.objects.get(pk=self.member.pk), Node)


class ViewerDefectsTests(ReadCase):
    """Defects seen on a real host: ANSI colours, bottom of the log, the date, the download."""

    def log_page(self, text: str, **query):
        """Ask for a log, finish the job with ``text``, return the result fragment."""
        self.client.post(self.url("logs"), {"node": self.member.pk, "lines": "50"}, **HTMX)
        operation = Operation.objects.filter(kind=Operation.Kind.CONTAINER_LOGS).latest("pk")
        run(operation, {"node": "tool1", "lines": 2, "truncated": False, "text": text})
        return self.client.get(self.url("logs"), {"op": operation.pk, **query}, **HTMX)

    def test_log_levels_are_guessed_from_the_text(self) -> None:
        """systemd, syslog severities, logfmt, JSON and plain words."""
        cases = {
            "[FAILED] Failed to start X.": "error",
            "RP/0/RP0/CPU0: ifmgr[134]: %PKT_INFRA-LINK-3-UPDOWN : Interface Gi0, Down": "error",
            "emsd[1115]: %INFRA-WARN_INSECURE-4-INSECURE_FEATURE_WARN : gRPC": "warning",
            "%SYS-5-CONFIG_I: Configured from console": "",
            'ts=1 level=error msg="no route"': "error",
            '{"level":"warn","msg":"slow"}': "warning",
            "2026-11-10 ERROR worker died": "error",
            "WARNING: low disk": "warning",
            "[  OK  ] Reached target Network.": "ok",
            "an error page was served": "",
        }
        for line, level in cases.items():
            with self.subTest(line=line):
                self.assertEqual(reads.log_view(line)["blocks"][0]["lines"][0]["level"], level)

    def test_log_view_ends_and_folds(self) -> None:
        """\\r\\r\\n and \\r\\n are one line end; 8 [  OK  ] lines in a row fold, 7 do not."""
        view = reads.log_view("a\r\r\nb\r\nc\n")
        self.assertEqual([b["lines"][0]["text"] for b in view["blocks"]], ["a", "b", "c"])
        self.assertEqual(view["text"], "a\nb\nc")
        eight = reads.log_view("[  OK  ] x\n" * 8)
        self.assertEqual(len(eight["blocks"]), 1)
        self.assertTrue(eight["blocks"][0]["fold"])
        seven = reads.log_view("[  OK  ] x\n" * 7)
        self.assertEqual(len(seven["blocks"]), 7)

    def test_strip_ansi(self) -> None:
        """Colours, cursor moves, titles and lone escapes go; the text stays."""
        cases = {
            "\x1b[32m[INFO]\x1b[0m started": "[INFO] started",
            "\x1b[1;31;40mred\x1b[0m": "red",
            "a\x1b[2K\x1b[1Gb": "ab",
            "\x1b]0;title\x07text": "text",
            "\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\": "link",
            "x\x1bcy": "xy",
            "no escape [32m stays": "no escape [32m stays",
            "tail\x1b": "tail",
        }
        for raw, clean in cases.items():
            self.assertEqual(reads.strip_ansi(raw), clean, repr(raw))

    def test_the_log_page_has_no_escape_and_the_text_is_escaped(self) -> None:
        """No ESC byte, no raw colour code, and HTML in a log is not HTML."""
        page = self.log_page("\x1b[32m[INFO]\x1b[0m ok <b>x</b>\n")
        html = page.content.decode()
        self.assertNotIn("\x1b", html)
        self.assertNotIn("[32m", html)
        self.assertIn("[INFO] ok &lt;b&gt;x&lt;/b&gt;", html)

    def test_opens_at_the_bottom_with_a_wrap_box(self) -> None:
        """The box scrolls to the last lines at load, and a check box wraps the lines."""
        page = self.log_page("a\nb\n")
        self.assertContains(page, "set my scrollTop to my scrollHeight")
        self.assertContains(page, 'name="wrap"')
        self.assertContains(page, "Wrap lines")
        self.assertContains(page, 'class="ns-mono lab-log"')
        self.assertNotContains(page, 'name="wrap" value="1" checked')
        wrapped = self.log_page("a\nb\n", wrap="1")
        self.assertContains(wrapped, 'class="ns-mono lab-log lab-log--wrap"')
        self.assertContains(wrapped, 'value="1" checked')

    def test_lines_are_numbered_coloured_and_counted(self) -> None:
        """One line per line of the console (\\r\\r\\n is one end), its level, the counts, and a
        long run of [  OK  ] folded."""
        ok = "".join(f"[  OK  ] Started unit {i}.\r\r\n" for i in range(9))
        text = ok + "[FAILED] Failed to start rsyslog.\r\r\n%PKT-4-WARN : slow\r\r\nplain\r\r\n"
        page = self.log_page(text)
        self.assertContains(page, 'class="lab-log-line"', count=1)
        self.assertContains(page, "lab-log-line is-ok", count=9)
        self.assertContains(page, "9 lines [  OK  ] folded")
        self.assertContains(page, '<span class="lab-log-n" aria-hidden="true">12</span>')
        self.assertContains(page, "1 error")
        self.assertContains(page, "1 warning")
        self.assertContains(page, "data-logs-next-error")
        self.assertContains(page, 'data-logs-download="tool1.log"')

    def test_the_first_read_does_not_force_its_lines_on_the_toolbar(self) -> None:
        """The values of the first read stay on it: the toolbar form, swapped inside, posts the
        lines chosen, not those of the first read."""
        dialog = self.client.get(self.url("logs"), {"node": self.member.pk}, **HTMX)
        body = dialog.content.decode()
        self.assertIn("data-logs-first-read", body)
        self.assertIn('<div id="logs-body"><p class="ns-muted">Reading', body)

    def test_lines_and_live_read_again_through_htmx(self) -> None:
        """A change of the lines or of Live posts the form through its hx-trigger; the
        client-side toggles (errors only, wrap) do not."""
        page = self.log_page("a\nb\n")
        self.assertContains(
            page,
            "hx-trigger=\"submit, change[target.matches('[data-logs-lines], [data-logs-live]')]\"",
        )

    def test_choices_travel_with_a_live_read(self) -> None:
        """Live polls out of sight and its finished read replaces the lines."""
        response = self.client.post(
            self.url("logs"),
            {"node": self.member.pk, "lines": "50", "live": "1", "errors": "1", "q": "rsyslog"},
            **HTMX,
        )
        self.assertContains(response, 'hx-target="#logs-poll"')
        self.assertContains(response, "&amp;errors=1&amp;live=1")
        self.assertContains(response, "&amp;q=rsyslog")
        page = self.log_page("x\n", live="1", errors="1")
        self.assertEqual(page["HX-Retarget"], "#logs-body")
        self.assertContains(page, 'hx-trigger="every 5s"')
        self.assertContains(page, "lab-log--errors")

    def test_wrap_is_kept_while_waiting(self) -> None:
        """The poll of a pending read carries the choice."""
        response = self.client.post(
            self.url("logs"), {"node": self.member.pk, "lines": "50", "wrap": "1"}, **HTMX
        )
        self.assertContains(response, "&amp;wrap=1")

    def test_modified_has_a_space(self) -> None:
        """Date and time are two words, never glued."""
        self.client.post(self.url("volume-files"), {"volume": self.volume.pk, "path": "/"}, **HTMX)
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        entries = [{"name": "a.txt", "type": "file", "size": 3, "mtime": "2026-11-04T14:04:09Z"}]
        run(operation, {"path": "/", "entries": entries, "truncated": False})
        page = self.client.get(self.url("volume-files"), {"op": operation.pk}, **HTMX)
        self.assertContains(page, "2026-11-04 14:04")
        self.assertNotContains(page, "2026-11-0414")

    def test_get_and_download_links_work(self) -> None:
        """Get posts for a file; the finished read offers a real link with the download attribute,
        and that link sends the file under its name, once."""
        import re

        entries = [{"name": "app.yml", "type": "file", "size": 5, "mtime": "2026-11-04T14:04:09Z"}]
        self.client.post(self.url("volume-files"), {"volume": self.volume.pk, "path": "/"}, **HTMX)
        listing = Operation.objects.get(kind=Operation.Kind.VOLUME_BROWSE)
        run(listing, {"path": "/", "entries": entries, "truncated": False})
        page = self.client.get(
            self.url("volume-files"), {"op": listing.pk}, **HTMX
        ).content.decode()
        get = re.search(r'<a href="#"[^>]*data-action="volume-read"', page)
        self.assertIsNotNone(get)
        self.assertIn(f'hx-post="{self.url("volume-files")}"', get.group(0))
        self.assertIn('"action": "file"', get.group(0))
        self.assertIn('"path": "/app.yml"', get.group(0))
        self.start_file("/app.yml")
        reading = Operation.objects.filter(kind=Operation.Kind.VOLUME_BROWSE).latest("pk")
        run(
            reading,
            {"path": "/app.yml", "size": 5, "content": base64.b64encode(b"a: 1\n").decode()},
        )
        done = self.client.get(
            self.url("volume-files"), {"op": reading.pk}, **HTMX
        ).content.decode()
        link = re.search(r'<a class="btn btn-sm btn-primary" href="([^"]+)" download[^>]*>', done)
        self.assertIsNotNone(link, "the download link has a real href and the download attribute")
        response = self.client.get(link.group(1).replace("&amp;", "&"))
        self.assertEqual(response.content, b"a: 1\n")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="app.yml"')

    def start_file(self, path: str) -> None:
        """Ask for a file."""
        self.client.post(
            self.url("volume-files"),
            {"volume": self.volume.pk, "path": path, "action": "file"},
            **HTMX,
        )

    def test_download_names_with_quotes_and_unicode(self) -> None:
        """A file name with a quote, a space or an accent is sent safely (RFC 6266)."""
        for name in ('we"ird name.txt', "résumé.txt", "a b.cfg"):
            with self.subTest(name=name):
                self.start_file("/" + name)
                operation = Operation.objects.filter(kind=Operation.Kind.VOLUME_BROWSE).latest("pk")
                run(
                    operation,
                    {"path": "/" + name, "size": 1, "content": base64.b64encode(b"x").decode()},
                )
                response = self.client.get(self.url("volume-download"), {"op": operation.pk})
                header = response["Content-Disposition"]
                self.assertTrue(header.startswith("attachment; filename"), header)
                self.assertNotIn('we"ird', header, "a quote in the name does not break the header")
                self.assertEqual(response.content, b"x")
