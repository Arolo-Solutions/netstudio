"""Images for daemons: archive download, inventory images, image job results."""

import json
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings

from apps.catalog.models import Image
from apps.daemonapi.services.host_images import match_new_image, normalize_reference
from apps.daemonapi.tests.helpers import LAYERS, bearer, get, post, stored_image
from apps.daemonapi.views.images import parse_range
from apps.hosts.models import HostImage
from apps.hosts.tests.helpers import enroll, make_host
from apps.operations.models import Job, Operation
from apps.operations.services import claim_job, remove_image, send_image


class StoreTestCase(TestCase):
    """A test with an empty ``IMAGE_STORE`` in a temporary directory, and an enrolled host."""

    def setUp(self) -> None:
        """Point ``IMAGE_STORE`` at a fresh directory; enroll a host."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        store = override_settings(IMAGE_STORE=self.store)
        store.enable()
        self.addCleanup(store.disable)
        self.host = make_host()
        enroll(self.host)


class ParseRangeTests(TestCase):
    """``Range`` headers of a resumed download."""

    def test_forms(self) -> None:
        """Open, closed and suffix ranges; ignored and unsatisfiable ones."""
        self.assertEqual(parse_range("bytes=100-", 1000), (100, 999))
        self.assertEqual(parse_range("bytes=100-199", 1000), (100, 199))
        self.assertEqual(parse_range("bytes=900-5000", 1000), (900, 999))
        self.assertEqual(parse_range("bytes=-100", 1000), (900, 999))
        self.assertEqual(parse_range("bytes=-5000", 1000), (0, 999))
        self.assertIsNone(parse_range("", 1000))
        self.assertIsNone(parse_range("bytes=0-1,5-6", 1000))
        self.assertIsNone(parse_range("items=0-1", 1000))
        self.assertIsNone(parse_range("bytes=-", 1000))
        self.assertIs(parse_range("bytes=1000-", 1000), False)
        self.assertIs(parse_range("bytes=200-100", 1000), False)
        self.assertIs(parse_range("bytes=-0", 1000), False)


class ArchiveTests(StoreTestCase):
    """``GET /daemon/v1/images/<id>/archive``."""

    def setUp(self) -> None:
        """A ready image with its archive."""
        super().setUp()
        self.image = stored_image(self.store)
        self.data = (self.store / self.image.archive_path).read_bytes()

    def body(self, response) -> bytes:
        """Return the streamed body."""
        return b"".join(response.streaming_content)

    @override_settings(IMAGE_ACCEL_REDIRECT=True)
    def test_accel_redirect(self) -> None:
        """Behind Caddy: X-Accel-Redirect to the internal path, the colon escaped."""
        response = get(self.client, f"images/{self.image.pk}/archive", self.host)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertEqual(
            response["X-Accel-Redirect"], f"/_protected/images/sha256%3A{'4e' * 32}.tar"
        )
        self.assertIn("X-NetStudio-Version", response)

    @override_settings(IMAGE_ACCEL_REDIRECT=False)
    def test_whole_file(self) -> None:
        """Without Caddy: the archive, with Accept-Ranges and an ETag."""
        response = get(self.client, f"images/{self.image.pk}/archive", self.host)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.body(response), self.data)
        self.assertEqual(response["Content-Length"], str(len(self.data)))
        self.assertEqual(response["Accept-Ranges"], "bytes")
        self.assertEqual(response["Content-Type"], "application/x-tar")
        self.assertTrue(response["ETag"])

    @override_settings(IMAGE_ACCEL_REDIRECT=False)
    def test_resume_with_range(self) -> None:
        """A cut download resumes from where it stopped: 206 and the rest of the file."""
        first = self.data[:3000]
        response = self.client.get(
            f"/daemon/v1/images/{self.image.pk}/archive",
            headers={**bearer(self.host), "Range": "bytes=3000-"},
        )
        self.assertEqual(response.status_code, 206)
        rest = self.body(response)
        self.assertEqual(first + rest, self.data)
        size = len(self.data)
        self.assertEqual(response["Content-Range"], f"bytes 3000-{size - 1}/{size}")
        self.assertEqual(response["Content-Length"], str(size - 3000))

    @override_settings(IMAGE_ACCEL_REDIRECT=False)
    def test_if_range(self) -> None:
        """A matching If-Range keeps the range; another one gets the whole file."""
        url = f"/daemon/v1/images/{self.image.pk}/archive"
        etag = get(self.client, f"images/{self.image.pk}/archive", self.host)["ETag"]
        headers = {**bearer(self.host), "Range": "bytes=10-19"}
        same = self.client.get(url, headers={**headers, "If-Range": etag})
        self.assertEqual(same.status_code, 206)
        self.assertEqual(self.body(same), self.data[10:20])
        other = self.client.get(url, headers={**headers, "If-Range": '"old"'})
        self.assertEqual(other.status_code, 200)
        self.assertEqual(self.body(other), self.data)

    @override_settings(IMAGE_ACCEL_REDIRECT=False)
    def test_range_past_the_end(self) -> None:
        """416 with the size of the file."""
        response = self.client.get(
            f"/daemon/v1/images/{self.image.pk}/archive",
            headers={**bearer(self.host), "Range": f"bytes={len(self.data)}-"},
        )
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response["Content-Range"], f"bytes */{len(self.data)}")
        self.assertEqual(response.json()["code"], "range_not_satisfiable")

    def test_no_archive(self) -> None:
        """Unknown image, image not ready, archive missing on disk: 404."""
        pulling = Image.objects.create(
            repository="alpine", tag="3", source=Image.Source.REGISTRY, status="pulling"
        )
        missing = stored_image(self.store, "busybox", "1", image_id="sha256:" + "b0" * 32)
        (self.store / missing.archive_path).unlink()
        outside = stored_image(
            self.store, "debian", "13", image_id="sha256:" + "c0" * 32, archive_path="../x.tar"
        )
        for image_id in (999999, pulling.pk, missing.pk, outside.pk):
            with self.subTest(image=image_id):
                response = get(self.client, f"images/{image_id}/archive", self.host)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()["code"], "image_not_found")

    def test_needs_the_credential(self) -> None:
        """No credential, or a revoked one: 401."""
        response = self.client.get(f"/daemon/v1/images/{self.image.pk}/archive")
        self.assertEqual(response.status_code, 401)
        self.host.daemon_credential.revoked_at = self.host.daemon_credential.issued_at
        self.host.daemon_credential.save()
        response = get(self.client, f"images/{self.image.pk}/archive", self.host)
        self.assertEqual(response.status_code, 401)


class InventoryImageTests(StoreTestCase):
    """``HostImage`` from the ``images`` of the inventory."""

    def setUp(self) -> None:
        """Two images in the library."""
        super().setUp()
        self.nginx = stored_image(self.store)
        self.srl = stored_image(
            self.store,
            "ghcr.io/nokia/srlinux",
            "25.7.1",
            image_id="sha256:" + "5a" * 32,
            layers=["sha256:" + "11" * 32],
        )

    def inventory(self, *images) -> None:
        """Send an inventory with ``images``."""
        response = post(self.client, "inventory", {"images": list(images)}, self.host)
        self.assertEqual(response.status_code, 202, response.content)

    def present(self) -> set[int]:
        """Return the ids of the images present on the host."""
        return set(
            HostImage.objects.filter(host=self.host, present=True).values_list(
                "image_id", flat=True
            )
        )

    def test_match_on_id_or_layers(self) -> None:
        """Classic store: the config digest; containerd store: the layers."""
        self.inventory(
            {"reference": "nginx:1.29-alpine", "id": self.nginx.image_id},
            {
                "reference": "ghcr.io/nokia/srlinux:25.7.1",
                "id": "sha256:" + "ff" * 32,
                "layers": ["sha256:" + "11" * 32],
            },
        )
        self.assertEqual(self.present(), {self.nginx.pk, self.srl.pk})
        row = HostImage.objects.get(host=self.host, image=self.nginx)
        self.assertIsNotNone(row.loaded_at)

    def test_no_match(self) -> None:
        """Same reference with other content, unknown reference: not the library image."""
        self.inventory(
            {"reference": "nginx:1.29-alpine", "id": "sha256:" + "ee" * 32, "layers": ["x"]},
            {"reference": "redis:8", "id": "sha256:" + "dd" * 32},
        )
        self.assertEqual(self.present(), set())

    def test_docker_hub_prefix(self) -> None:
        """Docker may spell a Docker Hub image in full."""
        self.assertEqual(normalize_reference("docker.io/library/nginx:1"), "nginx:1")
        self.assertEqual(normalize_reference("docker.io/grafana/grafana:12"), "grafana/grafana:12")
        self.assertEqual(normalize_reference("ghcr.io/a/b:1"), "ghcr.io/a/b:1")
        self.inventory({"reference": "docker.io/library/nginx:1.29-alpine", "layers": LAYERS})
        self.assertEqual(self.present(), {self.nginx.pk})

    def test_gone_and_back(self) -> None:
        """An image missing from the next inventory is absent; back again, loaded_at moves."""
        self.inventory({"reference": "nginx:1.29-alpine", "id": self.nginx.image_id})
        first = HostImage.objects.get(image=self.nginx).loaded_at
        self.inventory()
        row = HostImage.objects.get(image=self.nginx)
        self.assertFalse(row.present)
        self.inventory({"reference": "nginx:1.29-alpine", "id": self.nginx.image_id})
        row.refresh_from_db()
        self.assertTrue(row.present)
        self.assertGreater(row.loaded_at, first)

    def test_older_copy(self) -> None:
        """A superseded copy still on the host is recognised as itself, not as the new one."""
        newer = Image.objects.create(
            repository="nginx",
            tag="1.29-alpine",
            image_id="sha256:" + "6b" * 32,
            source=Image.Source.REGISTRY,
            status=Image.Status.PULLING,
        )
        self.nginx.supersede(newer)
        self.inventory({"reference": "nginx:1.29-alpine", "id": self.nginx.image_id})
        self.assertEqual(self.present(), {self.nginx.pk})

    def test_image_added_after_the_inventory(self) -> None:
        """An image the host already has, pulled into the library after the last inventory, is
        present at once: the studio does not warn "not on the host yet"."""
        multitool = {
            "reference": "ghcr.io/srl-labs/network-multitool:latest",
            "id": "sha256:" + "f6" * 32,
            "layers": ["sha256:" + "22" * 32],
        }
        self.inventory(multitool, {"reference": "nginx:1.29-alpine", "id": self.nginx.image_id})
        self.host.refresh_from_db()
        self.assertEqual(len(self.host.inventory_images), 2)
        image = stored_image(
            self.store,
            "ghcr.io/srl-labs/network-multitool",
            "latest",
            image_id="sha256:" + "a1" * 32,
            layers=["sha256:" + "22" * 32],
        )
        other = make_host("lab-host-2")
        self.assertNotIn(image.pk, self.present())
        match_new_image(image)
        self.assertIn(image.pk, self.present())
        self.assertFalse(HostImage.objects.filter(host=other, image=image).exists())
        # Another copy of the reference (other content) is not taken for it.
        newer = stored_image(
            self.store,
            "ghcr.io/srl-labs/network-multitool",
            "latest",
            image_id="sha256:" + "b2" * 32,
            layers=["sha256:" + "33" * 32],
            status=Image.Status.PULLING,
        )
        image.supersede(newer)
        match_new_image(newer)
        self.assertNotIn(newer.pk, self.present())

    def test_other_hosts_untouched(self) -> None:
        """An inventory only changes its own host."""
        other = make_host("lab-host-2")
        HostImage.objects.create(host=other, image=self.nginx, present=True)
        self.inventory()
        self.assertTrue(HostImage.objects.get(host=other).present)

    def test_bad_images(self) -> None:
        """An item without reference, or with bad layers: 400."""
        for item in ({"id": "x"}, {"reference": "a:1", "layers": "x"}, "nginx"):
            with self.subTest(item=item):
                response = post(self.client, "inventory", {"images": [item]}, self.host)
                self.assertEqual(response.status_code, 400)


class ImageJobResultTests(StoreTestCase):
    """Results of ``images.ensure`` and ``images.remove``."""

    def setUp(self) -> None:
        """An image in the library."""
        super().setUp()
        self.image = stored_image(self.store)

    def run_job(self, operation: Operation, result: dict, status: str = "succeeded") -> Job:
        """Claim the job of ``operation`` and post ``result``; return the job."""
        job = operation.jobs.get()
        claim_job(self.host, job.pk)
        body = {"status": status, "result": result}
        if status == "failed":
            body["error"] = "no space left"
        response = post(self.client, f"jobs/{job.pk}/result", body, self.host)
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        return job

    def test_loaded_then_removed(self) -> None:
        """The image is present after ensure, absent after remove; the log says so."""
        operation = send_image(self.image, self.host)
        job = self.run_job(operation, {"images": [{"id": self.image.pk, "status": "loaded"}]})
        self.assertEqual(job.status, Job.Status.SUCCEEDED)
        row = HostImage.objects.get(host=self.host, image=self.image)
        self.assertTrue(row.present)
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertIn("images: 1 needed, 1 loaded", operation.log)

        operation = remove_image(self.image, self.host)
        self.run_job(operation, {"images": [{"id": self.image.pk, "status": "removed"}]})
        row.refresh_from_db()
        self.assertFalse(row.present)
        operation.refresh_from_db()
        self.assertIn("images: 1 removed", operation.log)

    def test_failed_transfer(self) -> None:
        """An error is logged with its message; the image stays absent."""
        operation = send_image(self.image, self.host)
        result = {"images": [{"id": self.image.pk, "status": "error", "error": "disk full"}]}
        job = self.run_job(operation, result, status="failed")
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertFalse(HostImage.objects.filter(present=True).exists())
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("nginx:1.29-alpine: failed: disk full", operation.log)

    def test_failed_image_logged_once(self) -> None:
        """The daemon's job error names the image: no second line for it."""
        operation = send_image(self.image, self.host)
        job = operation.jobs.get()
        post(self.client, f"jobs/{job.pk}/claim", None, self.host)
        body = {
            "status": "failed",
            "error": "nginx:1.29-alpine: Docker could not load the archive: disk full",
            "result": {
                "images": [
                    {
                        "id": self.image.pk,
                        "status": "error",
                        "error": "Docker could not load the archive: disk full",
                    }
                ]
            },
        }
        post(self.client, f"jobs/{job.pk}/result", body, self.host)
        operation.refresh_from_db()
        self.assertEqual(operation.log.count("disk full"), 1, operation.log)
        self.assertIn("images: 1 needed, 1 failed", operation.log)

    def test_in_use(self) -> None:
        """A removal Docker refused keeps the image present."""
        HostImage.objects.create(host=self.host, image=self.image, present=True)
        operation = remove_image(self.image, self.host)
        self.run_job(operation, {"images": [{"id": self.image.pk, "status": "in_use"}]})
        self.assertTrue(HostImage.objects.get(image=self.image).present)
        operation.refresh_from_db()
        self.assertIn("images: 1 in use", operation.log)
        self.assertIn("nginx:1.29-alpine: not removed, a container uses it", operation.log)

    def test_present_is_one_count_line(self) -> None:
        """An image already there: one count line, no second line per image (daemon logs it)."""
        operation = send_image(self.image, self.host)
        self.run_job(operation, {"images": [{"id": self.image.pk, "status": "present"}]})
        operation.refresh_from_db()
        self.assertIn(f"images: 1 needed, 1 already on {self.host.name}", operation.log)
        self.assertNotIn("nginx:1.29-alpine: already on the host", operation.log)

    def test_images_not_asked_are_ignored(self) -> None:
        """An id that is not in the payload changes nothing."""
        other = stored_image(self.store, "redis", "8", image_id="sha256:" + "7c" * 32)
        operation = send_image(self.image, self.host)
        self.run_job(operation, {"images": [{"id": other.pk, "status": "loaded"}]})
        self.assertFalse(HostImage.objects.exists())

    def test_unreadable_result_fails_the_job(self) -> None:
        """An unknown status fails the job with the handler message."""
        operation = send_image(self.image, self.host)
        job = self.run_job(operation, {"images": [{"id": self.image.pk, "status": "copied"}]})
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertIn("could not apply", job.error)
        self.assertFalse(HostImage.objects.exists())

    def test_result_shape(self) -> None:
        """``images`` must be a list of objects with an integer id."""
        operation = send_image(self.image, self.host)
        job = self.run_job(operation, {"images": {"id": 1}})
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertEqual(json.loads(json.dumps(job.result)), {"images": {"id": 1}})
