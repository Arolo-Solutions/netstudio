"""Free disk space: disk usage, the dialog, the prune and its result, the warnings."""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.tests.images.factories import make_image
from apps.hosts.models import HostImage
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_app_template, make_lab, make_node
from apps.labs.views.start import transfer_too_big
from apps.operations.models import Job, Operation
from apps.operations.prune_results import prune_summary
from apps.operations.services import finish_job
from apps.operations.services.jobs import claim_job
from apps.operations.services.operations import create_operation
from apps.operations.services.prune import (
    PruneRefused,
    disk_report,
    image_ids,
    prune_host,
    prune_payload,
    read_disk_usage,
)

GB = 1024**3

#: A disk usage like clab-multivendor, see tests/contract/prune.json.
USAGE = {
    "images": [
        {
            "ids": ["sha256:ceos-a", "sha256:ceos-b"],
            "references": ["vrnetlab/ceos:4.35", "registry.arolo-solutions.com/netos/ceos:4.35"],
            "size_bytes": 2 * GB,
            "containers": ["clab-mv-r2"],
            "running": True,
        },
        {
            "ids": ["sha256:srl"],
            "references": ["ghcr.io/nokia/srlinux:25.7.1"],
            "size_bytes": GB,
            "containers": [],
            "running": False,
        },
        {
            "ids": ["sha256:mt"],
            "references": ["ghcr.io/srl-labs/network-multitool:latest"],
            "size_bytes": 100 * 1024**2,
            "containers": [],
            "running": False,
        },
        {
            "ids": ["sha256:alpine"],
            "references": ["alpine:latest"],
            "size_bytes": 13 * 1024**2,
            "containers": [],
            "running": False,
        },
    ],
    "containers": [
        {
            "id": "c1",
            "name": "clab-mv-r2",
            "state": "running",
            "size_bytes": 5,
            "lab": "mv",
            "netstudio": False,
            "prunable": False,
        },
        {
            "id": "c2",
            "name": "scratch",
            "state": "exited",
            "size_bytes": 4096,
            "lab": "",
            "netstudio": False,
            "prunable": True,
        },
    ],
    "build_cache": {"entries": 28, "size_bytes": 24 * GB, "reclaimable_bytes": 6 * GB},
}


class PruneTestCase(TestCase):
    """A host with a library image (SR Linux) no lab uses and one a lab uses (multitool)."""

    def setUp(self):
        self.admin = make_user("admin")
        self.host = make_host()
        enroll(self.host)
        self.host.inventory_images = [
            {"reference": "ghcr.io/nokia/srlinux:25.7.1", "id": "sha256:srl", "layers": []},
            {
                "reference": "ghcr.io/srl-labs/network-multitool:latest",
                "id": "sha256:mt",
                "layers": [],
            },
            {"reference": "alpine:latest", "id": "sha256:alpine", "layers": []},
        ]
        self.host.save()
        srl = make_image("ghcr.io/nokia/srlinux", "25.7.1", image_id="sha256:srl-config")
        HostImage.objects.create(host=self.host, image=srl, present=True)
        lab = make_lab(make_user("owner", Role.LAB_USER), self.host)
        make_node(
            lab,
            make_app_template(),
            "app1",
            image_reference="ghcr.io/srl-labs/network-multitool:latest",
        )


class ServiceTests(PruneTestCase):
    """Sorting the disk usage into the four types, and the payload."""

    def test_image_ids(self):
        library, labs = image_ids(self.host)
        self.assertEqual(library, {"sha256:srl", "sha256:srl-config"})
        self.assertEqual(labs, {"sha256:mt"})

    def test_report(self):
        report = disk_report(self.host, USAGE)
        choices = {choice.key: choice for choice in report.choices}
        self.assertEqual(choices["build_cache"].size_bytes, 6 * GB)
        self.assertEqual(choices["unused_images"].names, ["alpine:latest"])
        self.assertEqual(choices["stopped_containers"].names, ["scratch"])
        self.assertEqual(choices["library_images"].names, ["ghcr.io/nokia/srlinux:25.7.1"])
        self.assertEqual(
            [c.key for c in report.choices if c.checked], ["build_cache", "unused_images"]
        )
        # The cEOS used by a running node (under two names) and the lab image are kept.
        self.assertEqual(len(report.kept), 2)
        self.assertEqual(report.total, 6 * GB + 13 * 1024**2)

    def test_payload_keeps_the_library_unless_chosen(self):
        default = prune_payload(self.host, {"build_cache", "unused_images"})
        self.assertEqual(
            default["keep_image_ids"], ["sha256:mt", "sha256:srl", "sha256:srl-config"]
        )
        self.assertEqual(default["remove_image_ids"], [])
        self.assertTrue(default["build_cache"] and default["unused_images"])
        self.assertFalse(default["stopped_containers"])
        library = prune_payload(self.host, {"library_images"})
        self.assertEqual(library["keep_image_ids"], ["sha256:mt"])
        self.assertEqual(library["remove_image_ids"], ["sha256:srl", "sha256:srl-config"])

    def test_prune_refusals(self):
        with self.assertRaisesMessage(PruneRefused, "at least one"):
            prune_host(self.host, self.admin, {"bogus"})
        operation = prune_host(self.host, self.admin, {"build_cache"})
        operation.refresh_from_db()
        self.assertEqual(operation.kind, Operation.Kind.HOST_PRUNE)
        self.assertEqual(operation.jobs.get().type, Job.Type.HOST_PRUNE)
        self.assertIn("Free disk space asked by admin: build cache.", operation.log)
        with self.assertRaisesMessage(PruneRefused, "already queued"):
            prune_host(self.host, self.admin, {"build_cache"})

    def test_no_prune_while_a_build_runs(self):
        # The image a build makes is unused until NetStudio records it, and the
        # build cache is in use: a prune would remove them.
        build = create_operation(Operation.Kind.IMAGE_BUILD, host=self.host, user=self.admin)
        with self.assertRaisesMessage(PruneRefused, "image build runs"):
            prune_host(self.host, self.admin, {"build_cache"})
        build.finish(Operation.Status.SUCCEEDED)
        prune_host(self.host, self.admin, {"build_cache"})

    def test_disk_usage_reused(self):
        first = read_disk_usage(self.host, self.admin)
        self.assertEqual(read_disk_usage(self.host, self.admin), first)
        job = first.jobs.get()
        claim_job(self.host, job.pk)
        finish_job(self.host, job.pk, "succeeded", USAGE)
        self.assertEqual(read_disk_usage(self.host, self.admin), first, "fresh: shown again")
        Operation.objects.filter(pk=first.pk).update(
            finished_at=first.created_at.replace(year=2020)
        )
        self.assertNotEqual(read_disk_usage(self.host, self.admin), first)


class ResultTests(PruneTestCase):
    """The summary of the prune in the host activity."""

    def test_summary(self):
        summary, lines = prune_summary(
            {
                "reclaimed_bytes": int(12.3 * GB),
                "build_cache_pruned": True,
                "images": [
                    {"references": ["alpine:latest"], "status": "removed"},
                    {"ids": ["sha256:x"], "references": [], "status": "removed"},
                    {"references": ["busy:1"], "status": "in_use", "error": "conflict"},
                ],
                "containers": [{"name": "scratch", "status": "error", "error": "boom"}],
            }
        )
        self.assertEqual(summary, "12.3 GB freed: build cache, 2 images")
        self.assertIn("Image busy:1 not removed (in use): conflict", lines)
        self.assertIn("Container scratch not removed: boom", lines)
        self.assertEqual(prune_summary({})[0], "Nothing freed")

    def test_job_result_titles_the_operation(self):
        operation = prune_host(self.host, self.admin, {"build_cache"})
        job = operation.jobs.get()
        claim_job(self.host, job.pk)
        finish_job(
            self.host, job.pk, "succeeded", {"reclaimed_bytes": 6 * GB, "build_cache_pruned": True}
        )
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(operation.summary, "6.0 GB freed: build cache")
        self.assertIn("6.0 GB freed: build cache.", operation.log)


class ViewTests(PruneTestCase):
    """The dialog: administrators only, polls, then the form; the warnings of the pages."""

    def setUp(self):
        super().setUp()
        self.url = reverse("hosts:prune", args=[self.host.pk])

    def test_admin_only(self):
        self.client.force_login(make_user("lab-user", Role.LAB_USER))
        self.assertEqual(self.client.get(self.url, **HTMX).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"types": ["build_cache"]}).status_code, 403)

    def test_dialog_polls_then_shows_the_types(self):
        self.client.force_login(self.admin)
        self.assertRedirects(
            self.client.get(self.url),
            reverse("hosts:detail", args=[self.host.pk]) + "?tab=overview",
            fetch_redirect_response=False,
        )
        dialog = self.client.get(self.url, **HTMX)
        self.assertContains(dialog, "Reading the disk usage")
        operation = Operation.objects.get(kind=Operation.Kind.HOST_DISK_USAGE)
        self.assertContains(dialog, f"?operation={operation.pk}")
        job = operation.jobs.get()
        claim_job(self.host, job.pk)
        finish_job(self.host, job.pk, "succeeded", USAGE)
        body = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertTemplateUsed(body, "host/partials/prune_body.html")
        self.assertNotContains(body, "every 2s")
        self.assertContains(body, "Build cache")
        self.assertContains(body, "6.0\xa0GB")
        self.assertContains(body, 'value="build_cache" checked')
        self.assertContains(body, 'value="stopped_containers">')

    def test_failed_read(self):
        self.client.force_login(self.admin)
        operation = read_disk_usage(self.host, self.admin)
        job = operation.jobs.get()
        claim_job(self.host, job.pk)
        finish_job(self.host, job.pk, "failed", {}, "Docker does not answer")
        body = self.client.get(self.url, {"operation": operation.pk}, **HTMX)
        self.assertContains(body, "Docker does not answer")

    def test_post_queues_the_prune(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, {"types": ["build_cache", "unused_images"]}, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertIn("?tab=overview", response["HX-Redirect"])
        job = Job.objects.get(type=Job.Type.HOST_PRUNE)
        self.assertTrue(job.payload["unused_images"])
        refused = self.client.post(self.url, {"types": ["build_cache"]}, **HTMX)
        self.assertEqual(refused.status_code, 422)
        self.assertContains(refused, "already queued", status_code=422)

    def test_disk_warning_and_panel(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse("hosts:detail", args=[self.host.pk]))
        self.assertContains(page, "Free disk space")
        self.assertNotContains(page, "host-disk-warning")
        self.host.facts = {**self.host.facts, "disk_free_bytes": 100 * GB}  # 1800 GB disk
        self.host.save()
        page = self.client.get(reverse("hosts:detail", args=[self.host.pk]))
        self.assertContains(page, "The disk of the host is 94 % full")

    def test_start_dialog_warns_when_images_do_not_fit(self):
        lab = Lab.objects.get()
        big = make_image("registry.example/big", "1", size_bytes=200 * GB)
        self.host.facts = {**self.host.facts, "disk_free_bytes": 100 * GB}
        self.host.save()
        lab.refresh_from_db()
        self.assertEqual(transfer_too_big(lab, [big]), 100 * GB)
        self.assertIsNone(transfer_too_big(lab, []))
        self.client.force_login(lab.owner)
        with (
            patch("apps.labs.views.start.start_updates", return_value=None),
            patch("apps.labs.views.start.split_transfers", return_value=([big], [], [])),
        ):
            dialog = self.client.get(reverse("labs:start", args=[lab.pk]), **HTMX)
        self.assertContains(dialog, "may not fit")
