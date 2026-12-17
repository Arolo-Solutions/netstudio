"""Operation log, steps and the admin Activity page."""

import csv
import io
import re
from datetime import UTC, datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.images.services import activity as image_activity
from apps.catalog.models import Image
from apps.catalog.tests.images.factories import make_image
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_user
from apps.operations.models import Job, Operation
from apps.operations.services import create_operation
from apps.operations.services.activity import (
    activity,
    duration,
    format_duration,
    line_level,
    log_lines,
    operation_steps,
    operation_title,
    target,
)
from apps.operations.tests.test_labs import LabTestCase, run_job

TABLE = {**HTMX, "HTTP_HX_TARGET": "activity-table"}


class LogTests(TestCase):
    """``Operation.append_log`` stamps each line; ``log_lines`` reads them back."""

    def test_lines_are_stamped_in_utc(self) -> None:
        """Every line starts with its UTC time; a multi-line entry keeps one time per line."""
        operation = create_operation(Operation.Kind.HOST_CHECK)
        operation.append_log(["first", "second\nthird"])
        operation.refresh_from_db()
        raw = operation.log.splitlines()
        self.assertEqual(len(raw), 3)
        for line in raw:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ")
        lines = log_lines(operation.log)
        self.assertEqual([line.text for line in lines], ["first", "second", "third"])
        self.assertLess(abs(lines[0].time - timezone.now()), timedelta(minutes=1))

    def test_line_without_time(self) -> None:
        """A line written before the stamps is kept, without a time."""
        (line,) = log_lines("old line\n")
        self.assertIsNone(line.time)
        self.assertEqual(line.text, "old line")

    def test_levels(self) -> None:
        """Errors, warnings and successes are told apart from the words of the line."""
        self.assertEqual(line_level("Job lab.deploy #3 failed: disk full"), "err")
        self.assertEqual(line_level("Job lab.inspect #4 expired: no news"), "err")
        # A count of none is not an error; one failure still is.
        line = "configurations of lab demo: 3 saved, 0 failed, in 29.1s"
        self.assertEqual(line_level(line), "")
        self.assertEqual(line_level("configurations of lab demo: 2 saved, 1 failed"), "err")
        self.assertEqual(line_level("Warning: volume data created empty"), "warn")
        self.assertEqual(line_level("Cancelled by a force stop."), "warn")
        self.assertEqual(line_level("Job lab.deploy #3 succeeded."), "ok")
        self.assertEqual(line_level("containerlab deploy dc-fabric"), "")

    def test_durations(self) -> None:
        """Durations read well: tenths below a second, then s, min and h."""
        self.assertEqual(format_duration(timedelta(seconds=0.2)), "0.2 s")
        self.assertEqual(format_duration(timedelta(seconds=14)), "14 s")
        self.assertEqual(format_duration(timedelta(minutes=3, seconds=52)), "3 min 52 s")
        self.assertEqual(format_duration(timedelta(hours=1, minutes=5)), "1 h 05 min")
        self.assertEqual(format_duration(None), "—")


class StepTests(LabTestCase):
    """The steps of a start follow its jobs."""

    def states(self, operation: Operation) -> list[tuple[str, str]]:
        """Return the (label, state) of every step of ``operation``."""
        return [(step.label, step.state) for step in operation_steps(operation)]

    def test_start_steps(self) -> None:
        """Checks done, then the next job is current and the others pending."""
        operation = self.start()
        self.assertEqual(
            self.states(operation),
            [
                ("Checks", "done"),
                ("Image transfer", "current"),
                ("Deploy", "pending"),
                ("Inspect", "pending"),
            ],
        )
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), {"images": []})
        self.assertEqual(
            self.states(operation)[1:3], [("Image transfer", "done"), ("Deploy", "current")]
        )

    def test_image_updates_step(self) -> None:
        """A start waiting for its image check has an Image updates step, done once jobs exist."""
        operation = create_operation(
            Operation.Kind.LAB_START, host=self.lab.host, lab=self.lab, user=self.user
        )
        self.assertEqual(self.states(operation), [("Checks", "done"), ("Image updates", "current")])
        operation.append_log(["updates: checking 1 registry image(s)"])
        operation.finish(Operation.Status.CANCELLED, "force stop")
        operation.refresh_from_db()
        self.assertEqual(self.states(operation)[1], ("Image updates", "failed"))

    def test_failed_step(self) -> None:
        """The failed job is the failed step; the ones after it stay pending."""
        operation = self.start()
        run_job(job_of(operation, Job.Type.IMAGES_ENSURE), {"images": []})
        run_job(job_of(operation, Job.Type.LAB_DEPLOY), error="host port already in use")
        operation.refresh_from_db()
        self.assertEqual(self.states(operation)[2:], [("Deploy", "failed"), ("Inspect", "pending")])

    def test_titles(self) -> None:
        """Titles carry the choices: the node restarted, the extraction."""
        operation = self.run_start()
        self.assertEqual(operation_title(operation), "Start lab")
        restart = Operation(kind=Operation.Kind.NODE_RESTART, options={"node": "leaf1"})
        self.assertEqual(operation_title(restart), "Restart node leaf1")
        stop = Operation(kind=Operation.Kind.LAB_STOP, options={"extract_configs": True})
        self.assertEqual(operation_title(stop), "Stop lab, with configuration extraction")
        stop.options["extract_failed"] = {}
        self.assertEqual(operation_title(stop), "Stop lab, configurations extracted")
        stop.options["extract_failed"] = {"spine1": "container exited"}
        self.assertEqual(operation_title(stop), "Stop lab, no configuration from spine1")


def job_of(operation: Operation, job_type: str) -> Job:
    """Return the job of ``job_type`` of ``operation``."""
    return operation.jobs.get(type=job_type)


class ActivityFixture(TestCase):
    """Operations on a lab, a host and an image, by two users and by NetStudio."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the data; one lab operation failed, one is old."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.alice = make_user("alice")
        cls.host = make_host()
        cls.lab = make_lab(cls.alice, cls.host)
        cls.image = make_image(source=Image.Source.UPLOAD)
        cls.start = create_operation(
            Operation.Kind.LAB_START, host=cls.host, lab=cls.lab, user=cls.alice
        )
        cls.start.append_log(["containerlab deploy dc-fabric", "Job lab.deploy #1 failed: boom"])
        cls.start.finish(Operation.Status.FAILED, "boom")
        cls.check = create_operation(Operation.Kind.HOST_CHECK, host=cls.host)
        cls.pull = create_operation(Operation.Kind.IMAGE_PULL, image=cls.image, user=cls.admin)
        cls.pull.finish(Operation.Status.SUCCEEDED)
        cls.old = create_operation(
            Operation.Kind.LAB_STOP, host=cls.host, lab=cls.lab, user=cls.alice
        )
        cls.old.finish(Operation.Status.SUCCEEDED)
        Operation.objects.filter(pk=cls.old.pk).update(
            created_at=timezone.now() - timedelta(days=20)
        )

    def ids(self, **filters: str) -> set[int]:
        """Return the ids of the operations ``activity`` selects with ``filters``."""
        return set(activity(filters).values_list("pk", flat=True))


class ActivityServiceTests(ActivityFixture):
    """``activity``: every filter of the toolbar."""

    def test_default_period_is_seven_days(self) -> None:
        """The old stop is out of the last 7 days, in the last 30 and in all time."""
        recent = {self.start.pk, self.check.pk, self.pull.pk}
        self.assertEqual(self.ids(), recent)
        self.assertEqual(self.ids(period="30"), recent | {self.old.pk})
        self.assertEqual(self.ids(period="all"), recent | {self.old.pk})

    def test_filters(self) -> None:
        """Target, kind, result, user and search."""
        self.assertEqual(self.ids(target="lab"), {self.start.pk})
        self.assertEqual(self.ids(target="host"), {self.check.pk})
        self.assertEqual(self.ids(target="image"), {self.pull.pk})
        self.assertEqual(self.ids(kind="image_pull"), {self.pull.pk})
        self.assertEqual(self.ids(result="failed"), {self.start.pk})
        self.assertEqual(self.ids(result="running"), {self.check.pk})
        self.assertEqual(self.ids(user="system"), {self.check.pk})
        self.assertEqual(self.ids(user=str(self.alice.pk)), {self.start.pk})
        self.assertEqual(self.ids(q="nginx"), {self.pull.pk})
        self.assertEqual(self.ids(q="dc-fab"), {self.start.pk})
        self.assertEqual(self.ids(kind="nonsense", user="x"), self.ids())

    def test_targets(self) -> None:
        """Lab, image and host targets; a deleted lab is named so."""
        self.assertEqual(target(self.start), ("flask", "dc-fabric"))
        self.assertEqual(target(self.pull), ("layers", "nginx:1.29-alpine"))
        self.assertEqual(target(self.check), ("server", "lab-host-1"))
        self.assertEqual(
            target(Operation(kind=Operation.Kind.LAB_DELETE)), ("flask", "deleted lab")
        )
        # A refused upload made no image: the archive is the target.
        upload = Operation(kind=Operation.Kind.IMAGE_UPLOAD, options={"filename": "truncated.tar"})
        self.assertEqual(target(upload), ("layers", "truncated.tar"))


class PartlyFailedFilterTests(ActivityFixture):
    """The Failed filter holds the operations that failed on some nodes ("Partly failed"),
    Success only those that failed nowhere."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A Run command that failed on one node of two, an extraction that failed on one
        node, and an extraction with nothing failed."""
        super().setUpTestData()

        def ended(kind: str, failed) -> Operation:
            operation = create_operation(kind, host=cls.host, lab=cls.lab, user=cls.alice)
            operation.options = {"extract_failed": failed}
            operation.save(update_fields=["options"])
            operation.finish(Operation.Status.SUCCEEDED, "")
            return operation

        cls.command = ended(Operation.Kind.NODE_EXEC, {"leaf1": "exit status 1"})
        cls.extract = ended(Operation.Kind.CONFIG_EXTRACT, {"spine1": "container exited"})
        cls.clean = ended(Operation.Kind.CONFIG_EXTRACT, {})

    def test_failed_holds_the_partly_failed(self) -> None:
        self.assertEqual(
            self.ids(result="failed"), {self.start.pk, self.command.pk, self.extract.pk}
        )
        self.assertEqual(self.ids(result="success"), {self.pull.pk, self.clean.pk})

    def test_export_of_the_failed(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:export"), {"result": "failed"})
        rows = list(csv.reader(io.StringIO(response.content.decode())))[1:]
        self.assertEqual(
            sorted(row[4] for row in rows), ["Failed", "Partly failed", "Partly failed"]
        )


class DurationTests(LabTestCase):
    """A queued, running or waiting operation shows no duration; it shows once it ended."""

    def test_no_duration_until_the_end(self) -> None:
        """A queued refresh, then running, then waiting: "—" on the lab Activity tab and in
        ``duration``, not a time frozen at render; finished: its run time."""
        operation = create_operation(
            Operation.Kind.LAB_REFRESH, host=self.host, lab=self.lab, user=self.user
        )
        Operation.objects.filter(pk=operation.pk).update(
            created_at=timezone.now() - timedelta(seconds=5)
        )
        self.client.force_login(self.user)
        url = reverse("labs:detail", args=[self.lab.pk]) + "?tab=activity"
        row = rf'data-operation="{operation.pk}".*?<td class="p2-num">([^<]*)</td>'
        for status in Operation.ACTIVE_STATUSES:
            with self.subTest(status=status):
                Operation.objects.filter(pk=operation.pk).update(status=status)
                operation.refresh_from_db()
                self.assertIsNone(duration(operation))
                html = self.client.get(url).content.decode()
                self.assertEqual(re.search(row, html, re.S).group(1), "—")
        started = timezone.now() - timedelta(seconds=4)
        Operation.objects.filter(pk=operation.pk).update(started_at=started)
        operation.refresh_from_db()
        operation.finish(Operation.Status.SUCCEEDED)
        operation.refresh_from_db()
        self.assertEqual(duration(operation), operation.finished_at - started)
        html = self.client.get(url).content.decode()
        self.assertRegex(re.search(row, html, re.S).group(1), r"^4\.\d s$")


class DeletedTargetTests(TestCase):
    """An operation keeps the name of its host, lab or image once they are deleted."""

    def test_deleted_host_and_image(self) -> None:
        """Check host and Send image name the deleted host; search and filters find them."""
        host = make_host("s1-fakehost")
        image = make_image(source=Image.Source.UPLOAD)
        check = create_operation(Operation.Kind.HOST_CHECK, host=host)
        push = create_operation(Operation.Kind.IMAGE_PUSH, host=host, image=image)
        self.assertEqual((check.host_name, push.image_reference), ("s1-fakehost", image.reference))
        host.delete()
        image.delete()
        check.refresh_from_db()
        push.refresh_from_db()
        self.assertIsNone(check.host_id)
        self.assertEqual(target(check), ("server", "s1-fakehost (deleted)"))
        self.assertEqual(
            target(push),
            ("layers", f"{image.reference} (deleted) → s1-fakehost (deleted)"),
        )
        ids = {check.pk, push.pk}
        self.assertEqual(set(activity({"q": "fakehost"}).values_list("pk", flat=True)), ids)
        self.assertEqual(set(activity({"target": "host"}).values_list("pk", flat=True)), {check.pk})
        self.assertEqual(set(activity({"target": "image"}).values_list("pk", flat=True)), {push.pk})

    def test_deleted_uploaded_image(self) -> None:
        """An upload gets its image when it ends; it keeps naming it once the image is deleted."""
        upload = create_operation(Operation.Kind.IMAGE_UPLOAD)
        image = make_image(source=Image.Source.UPLOAD)
        image_activity.succeed(upload, "uploaded", image=image)
        image.delete()
        upload.refresh_from_db()
        self.assertEqual(upload.image_reference, image.reference)
        self.assertEqual(target(upload), ("layers", f"{image.reference} (deleted)"))

    def test_deleted_lab(self) -> None:
        """A lab operation names the deleted lab; it stays under the Labs filter."""
        user = make_user("alice")
        host = make_host()
        lab = make_lab(user, host)
        start = create_operation(Operation.Kind.LAB_START, host=host, lab=lab, user=user)
        start.finish(Operation.Status.SUCCEEDED)
        lab.delete()
        start.refresh_from_db()
        self.assertEqual(target(start), ("flask", f"{lab.name} (deleted)"))
        self.assertEqual(set(activity({"target": "lab"}).values_list("pk", flat=True)), {start.pk})


class ActivityViewTests(ActivityFixture):
    """The admin Activity page."""

    def test_admin_only(self) -> None:
        """A lab user gets a 403; an anonymous user goes to the login page."""
        self.assertEqual(self.client.get(reverse("operations:activity")).status_code, 302)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("operations:activity")).status_code, 403)
        url = reverse("operations:detail", args=[self.start.pk])
        self.assertEqual(self.client.get(url, **HTMX).status_code, 403)
        self.assertEqual(self.client.get(reverse("operations:export")).status_code, 403)

    def test_full_page(self) -> None:
        """Toolbar, rows with user, title, target and result, the menu entry active."""
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"))
        self.assertContains(response, "<h1>Activity</h1>", html=False)
        self.assertContains(response, 'id="activity-table-filters"')
        self.assertContains(response, "Start lab")
        self.assertContains(response, "dc-fabric")
        self.assertContains(response, "nginx:1.29-alpine")
        self.assertContains(response, '<span class="badge--rose">Failed</span>', html=True)
        self.assertContains(response, '<span class="badge--gray">Queued</span>', html=True)
        self.assertContains(response, ">system<")
        self.assertNotContains(response, "(destroy)")
        self.assertContains(
            response, '<button class="ns-chev-btn" type="button" aria-expanded="false"'
        )
        self.assertIn("HX-Request", response["Vary"])

    def test_table_fragment(self) -> None:
        """The toolbar reloads only the table, with the export link out of band."""
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"), {"result": "failed"}, **TABLE)
        self.assertNotContains(response, "<h1>")
        self.assertContains(response, f'data-operation="{self.start.pk}"')
        self.assertNotContains(response, f'data-operation="{self.pull.pk}"')
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertContains(response, "export.csv?result=failed")

    def test_compact_cells(self) -> None:
        """Compact cells: short user (``Alice A.``), date and duration on one line, a
        long target cut with its full name in the tooltip."""
        from apps.operations.services.activity import short_user_label

        self.alice.first_name, self.alice.last_name = "Alice", "Martin"
        self.alice.save()
        self.assertEqual(short_user_label(self.alice), "Alice M.")
        self.assertEqual(short_user_label(self.admin), "admin")
        self.assertEqual(short_user_label(None), "system")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"))
        self.assertContains(response, 'title="Alice Martin">Alice M.</td>')
        self.assertContains(response, '<td class="p2-muted ns-nowrap">', count=3)
        self.assertContains(response, '<td class="p2-num ns-nowrap">', count=3)
        # The columns of the lab Activity tab, Target added after Operation.
        html = response.content.decode()
        heads = ["When", "Operation", "Target", "User", "Result", "Duration"]
        positions = [html.index(f">{label}<", html.index("<thead>")) for label in heads]
        self.assertEqual(positions, sorted(positions))
        self.assertContains(response, '<th class="p2-num">Duration</th>')
        self.assertContains(response, '<div class="p2-entity ns-target">')
        self.assertContains(response, 'title="dc-fabric">dc-fabric</span>')

    def test_empty(self) -> None:
        """No match: the empty state."""
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"), {"q": "nothing-here"}, **TABLE)
        self.assertContains(response, "Nothing matches these filters in this period.")
        self.assertContains(response, "<h3>No operation matches these filters</h3>")
        self.assertContains(response, 'href="/activity/">Clear filters</a>')
        self.assertNotContains(response, "No operation yet")

    def test_empty_fresh_install(self) -> None:
        """No operation at all (fresh database): not "nothing matches" with no filter set."""
        Operation.objects.all().delete()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"))
        self.assertContains(response, "No operation yet")
        self.assertNotContains(response, "Nothing matches")

    def test_pager(self) -> None:
        """Past 20 operations, a pager keeps the filters."""
        for _ in range(21):
            create_operation(Operation.Kind.HOST_CHECK, host=self.host).finish(
                Operation.Status.SUCCEEDED
            )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"), {"target": "host"}, **TABLE)
        self.assertContains(response, "Showing 1 to 20 of 22")
        self.assertContains(response, "?target=host&amp;page=2")
        page2 = self.client.get(
            reverse("operations:activity"), {"target": "host", "page": 2}, **TABLE
        )
        self.assertContains(page2, "Showing 21 to 22 of 22")

    def test_detail_row(self) -> None:
        """The expanded row shows the log with local times and levels, and the summary."""
        self.client.force_login(self.admin)
        url = reverse("operations:detail", args=[self.start.pk])
        response = self.client.get(url, **HTMX)
        self.assertContains(response, 'class="p2-detail"')
        self.assertContains(response, 'colspan="7"')
        self.assertContains(response, "containerlab deploy dc-fabric")
        self.assertContains(response, '<span class="err">Job lab.deploy #1 failed: boom</span>')
        self.assertContains(response, "Start lab failed")
        self.assertNotContains(response, "every 2s")
        self.assertTrue(re.search(r"\d\d:\d\d:\d\d containerlab", response.content.decode()))
        self.assertRedirects(self.client.get(url), reverse("operations:activity"))

    def test_running_detail_polls(self) -> None:
        """The log of a running operation polls itself; ``?part=log`` is the block alone."""
        self.client.force_login(self.admin)
        url = reverse("operations:detail", args=[self.check.pk])
        response = self.client.get(url, **HTMX)
        self.assertContains(response, 'hx-trigger="every 2s"')
        part = self.client.get(url, {"part": "log"}, **HTMX)
        self.assertNotContains(part, "p2-detail")
        self.assertContains(part, "ns-oplog")

    def test_export(self) -> None:
        """The CSV holds what the filters select."""
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:export"), {"period": "all"})
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0][:4], ["When", "User", "Operation", "Target"])
        self.assertEqual(len(rows), 5)
        failed = next(row for row in rows if row[4] == "Failed")
        self.assertEqual(failed[1:4], ["alice", "Start lab", "dc-fabric"])
        self.assertEqual(failed[6], "boom")

    def test_export_escapes_formulas(self) -> None:
        """A cell a user typed that starts like a formula is quoted (CSV injection)."""
        self.client.force_login(self.admin)
        Operation.objects.filter(pk=self.start.pk).update(summary='=HYPERLINK("http://x")')
        response = self.client.get(reverse("operations:export"), {"period": "all"})
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        failed = next(row for row in rows if row[4] == "Failed")
        self.assertEqual(failed[6], '\'=HYPERLINK("http://x")')

    def test_local_time_in_log(self) -> None:
        """The log shows the time in the display time zone (Europe/Paris)."""
        self.client.force_login(self.admin)
        operation = create_operation(Operation.Kind.HOST_CHECK, host=self.host)
        stamp = datetime(2026, 1, 15, 11, 0, 5, tzinfo=UTC)
        Operation.objects.filter(pk=operation.pk).update(
            log=f"{stamp:%Y-%m-%dT%H:%M:%SZ} winter line\n"
        )
        response = self.client.get(reverse("operations:detail", args=[operation.pk]), **HTMX)
        self.assertContains(response, "12:00:05 winter line")


class ActivityTableTests(ActivityFixture):
    """The Activity table: filters in the headers, sort on When, pages, the URL."""

    def rows(self, response) -> list[int]:
        """Return the ids of the operations of the rows, in their order."""
        return [int(pk) for pk in re.findall(r'data-operation="(\d+)"', response.content.decode())]

    def test_column_filters_in_the_headers(self) -> None:
        """Operation, Target, User, Result and the period are column filters, kept in the form."""
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:activity"), {"result": "failed"})
        for name in ("period", "kind", "target", "user", "result"):
            self.assertContains(response, f'name="{name}" value=', count=1)
        self.assertContains(response, 'name="result" value="failed" class="dashboard-filter"')
        self.assertContains(response, 'aria-label="Filter result (filtered)"')
        # The default period filters nothing: its icon stays gray.
        self.assertContains(response, 'aria-label="Filter when"')
        self.assertEqual(self.rows(response), [self.start.pk])

    def test_sort_on_when(self) -> None:
        """Newest first by default; ``sort=when`` turns it, with aria-sort on the header."""
        self.client.force_login(self.admin)
        newest = self.client.get(reverse("operations:activity"), **TABLE)
        self.assertEqual(self.rows(newest), [self.pull.pk, self.check.pk, self.start.pk])
        self.assertContains(newest, 'aria-sort="descending"')
        oldest = self.client.get(reverse("operations:activity"), {"sort": "when"}, **TABLE)
        self.assertEqual(self.rows(oldest), [self.start.pk, self.check.pk, self.pull.pk])
        self.assertContains(oldest, 'aria-sort="ascending"')

    def test_bad_values_are_ignored(self) -> None:
        """An unknown sort, page or filter value lists the default page."""
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("operations:activity"),
            {"sort": "summary", "page": "x", "result": "nope", "kind": "nope"},
            **TABLE,
        )
        self.assertEqual(self.rows(response), [self.pull.pk, self.check.pk, self.start.pk])
        self.assertNotContains(response, "(filtered)")

    def test_combined_filter_sort_and_page(self) -> None:
        """Search, filter, sort and page together; the pager keeps all of them."""
        for _ in range(21):
            create_operation(Operation.Kind.HOST_CHECK, host=self.host)
        self.client.force_login(self.admin)
        query = {"target": "host", "sort": "when", "period": "all", "q": self.host.name}
        response = self.client.get(reverse("operations:activity"), {**query, "page": 2}, **TABLE)
        self.assertContains(response, "Showing 21 to 22 of 22")
        self.assertContains(
            response, f'?target=host&amp;sort=when&amp;period=all&amp;q={self.host.name}"'
        )

    def test_swap_pushes_the_url_once(self) -> None:
        """A filter change goes in the history; the same URL asked again adds nothing."""
        self.client.force_login(self.admin)
        url = reverse("operations:activity")
        response = self.client.get(url, {"result": "failed"}, **TABLE)
        self.assertEqual(response["HX-Push-Url"], "/activity/?result=failed")
        same = self.client.get(
            url, {"result": "failed"}, **TABLE, HTTP_HX_CURRENT_URL=f"http://x{url}?result=failed"
        )
        self.assertNotIn("HX-Push-Url", same)

    def test_no_match_keeps_the_headers(self) -> None:
        """Filters that hide every row keep the headers, so a column filter can be undone."""
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("operations:activity"), {"user": "system", "result": "failed"}, **TABLE
        )
        self.assertContains(response, "<thead>")
        self.assertContains(response, "No operation matches these filters")
