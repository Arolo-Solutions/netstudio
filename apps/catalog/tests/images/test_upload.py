"""Tests of the resumable archive upload: services and views.

Archives are small ``docker save`` lookalikes built in a temporary image store; the chunk size
is patched so that one archive takes three chunks. The Celery task is called directly:
``verify_upload.delay`` is mocked and the on-commit callbacks are captured.
"""

import gzip
import hashlib
import io
import json
import math
import os
import shutil
import tarfile
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.images.services import upload as service
from apps.catalog.images.tasks import purge_abandoned_uploads, verify_upload
from apps.catalog.images.views.upload import GONE
from apps.catalog.models import Image, ImageUpload
from apps.catalog.tests.images.factories import make_image, make_user
from apps.hosts.models import HostImage
from apps.hosts.tests.helpers import make_host
from apps.operations.models import Operation

HTMX = {"HTTP_HX_REQUEST": "true"}
CREATE_URL = reverse("images:upload")
CONFIG = "c0" * 32
OTHER_CONFIG = "d1" * 32


def build_archive(
    tags: list[str] | None = None,
    config: str = CONFIG,
    images: int = 1,
    compress: bool = False,
    layer_bytes: int = 6000,
) -> bytes:
    """Return a docker-archive (``docker save`` layout) as bytes."""
    tags = ["vendors/ceos:4.35.0F"] if tags is None else tags
    entries = [
        {"Config": f"blobs/sha256/{config}", "RepoTags": tags, "Layers": ["blobs/sha256/layer"]}
        for _ in range(images)
    ]
    files = {
        "manifest.json": json.dumps(entries).encode(),
        f"blobs/sha256/{config}": b'{"architecture": "amd64"}',
        # Pseudo-random bytes, so a gzip archive stays about as large as a plain one.
        "blobs/sha256/layer": hashlib.shake_256(b"layer").digest(layer_bytes),
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    data = buffer.getvalue()
    return gzip.compress(data) if compress else data


class UploadTestCase(TestCase):
    """An administrator signed in, a temporary image store, three chunks per archive."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Users."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        """Temporary store, sign in, mocked task queue."""
        self.store = Path(tempfile.mkdtemp(prefix="netstudio-store-"))
        self.addCleanup(shutil.rmtree, self.store, ignore_errors=True)
        store_settings = override_settings(IMAGE_STORE=self.store)
        store_settings.enable()
        self.addCleanup(store_settings.disable)
        self.client.force_login(self.admin)
        patcher = mock.patch.object(verify_upload, "delay")
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def chunked(self, data: bytes, chunks: int = 3):
        """Patch the chunk size so that ``data`` takes ``chunks`` chunks."""
        return mock.patch.object(service, "CHUNK_SIZE", math.ceil(len(data) / chunks))

    def create(self, filename: str, size: int, **extra) -> dict:
        """POST a new upload; return the response."""
        return self.client.post(
            CREATE_URL,
            json.dumps({"filename": filename, "size_bytes": size}),
            content_type="application/json",
            **extra,
        )

    def put(self, upload_id: int, offset: int, body: bytes, **extra):
        """PUT one chunk."""
        url = reverse("images:upload_chunk", args=[upload_id]) + f"?offset={offset}"
        return self.client.put(url, body, content_type="application/octet-stream", **extra)

    def put_cut(self, upload_id: int, offset: int, sent: bytes, announced: int, stream=None):
        """PUT a chunk whose body stops after ``sent`` while announcing ``announced`` bytes."""
        stream = stream or io.BytesIO(sent)
        return self.put(
            upload_id, offset, b"x", CONTENT_LENGTH=str(announced), **{"wsgi.input": stream}
        )

    def upload_all(self, data: bytes, filename: str = "ceos.tar") -> ImageUpload:
        """Send ``data`` in three chunks and run the verification."""
        with self.chunked(data):
            state = self.create(filename, len(data)).json()
            size = state["chunk_size"]
            for offset in range(0, len(data), size):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.put(state["id"], offset, data[offset : offset + size])
                self.assertEqual(response.status_code, 200, response.content)
        verify_upload(state["id"])
        return ImageUpload.objects.get(pk=state["id"])


class ResumableUploadTests(UploadTestCase):
    """An upload in 3 chunks with an interruption, end to end."""

    def test_three_chunks_with_an_interruption(self) -> None:
        """A cut chunk is sent again from its start, after a new session resumed the upload."""
        data = build_archive()
        with self.chunked(data):
            response = self.create("cEOS64-lab-4.35.0F.tar", len(data))
            self.assertEqual(response.status_code, 201)
            state = response.json()
            upload_id, size = state["id"], state["chunk_size"]
            chunks = [data[i : i + size] for i in range(0, len(data), size)]
            self.assertEqual(len(chunks), 3)
            self.assertEqual(state["received_bytes"], 0)
            self.assertEqual(state["status"], "receiving")
            self.assertNotIn("temp_path", state)

            # Chunk 1 arrives whole.
            response = self.put(upload_id, 0, chunks[0])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["received_bytes"], size)

            # Chunk 2 is cut after half of its bytes: the server stays at the end of chunk 1.
            response = self.put_cut(upload_id, size, chunks[1][: size // 2], len(chunks[1]))
            self.assertEqual(response.status_code, 400)
            self.assertTrue(response.json()["retry"])
            self.assertEqual(response.json()["received_bytes"], size)

            # The browser comes back with the same file: the same upload resumes.
            response = self.create("cEOS64-lab-4.35.0F.tar", len(data))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["id"], upload_id)
            self.assertEqual(response.json()["received_bytes"], size)
            detail = self.client.get(reverse("images:upload_detail", args=[upload_id]))
            self.assertEqual(detail.json()["received_bytes"], size)

            # A chunk at another offset is refused with the state to resync from.
            response = self.put(upload_id, 2 * size, chunks[2])
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["received_bytes"], size)

            # Chunks 2 and 3, the last one queues the verification and answers at once.
            self.assertEqual(self.put(upload_id, size, chunks[1]).status_code, 200)
            with self.captureOnCommitCallbacks(execute=True):
                response = self.put(upload_id, 2 * size, chunks[2])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "verifying")
            self.assertEqual(response.json()["received_bytes"], len(data))
            self.delay.assert_called_once_with(upload_id)

        self.assertEqual(verify_upload(upload_id), "done")
        state = self.client.get(reverse("images:upload_detail", args=[upload_id])).json()
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["image"], "vendors/ceos:4.35.0F")
        image = Image.objects.get(reference="vendors/ceos:4.35.0F")
        self.assertEqual(image.source, Image.Source.UPLOAD)
        self.assertEqual(image.status, Image.Status.READY)
        self.assertEqual(image.image_id, f"sha256:{CONFIG}")
        self.assertEqual(image.size_bytes, len(data))
        self.assertEqual(image.added_by, self.admin)
        stored = self.store / image.archive_path
        self.assertEqual(image.archive_path, f"{image.pk}.tar")
        self.assertEqual(stored.read_bytes(), data)
        self.assertEqual(list((self.store / service.UPLOADS_DIR).iterdir()), [])


class ChunkTests(UploadTestCase):
    """The chunk view: short reads, offsets, lengths, states."""

    def start(self, data: bytes) -> dict:
        """Create an upload of ``data`` (three chunks)."""
        with self.chunked(data):
            return self.create("ceos.tar", len(data)).json()

    def test_short_read_leaves_received_bytes(self) -> None:
        """A body shorter than its Content-Length does not move received_bytes."""
        data = build_archive()
        state = self.start(data)
        size = state["chunk_size"]
        response = self.put_cut(state["id"], 0, data[:100], size)
        self.assertEqual(response.status_code, 400)
        upload = ImageUpload.objects.get(pk=state["id"])
        self.assertEqual(upload.received_bytes, 0)
        self.assertEqual(upload.status, ImageUpload.Status.RECEIVING)
        # The partial bytes are overwritten by the chunk sent again.
        self.assertEqual(self.put(state["id"], 0, data[:size]).status_code, 200)
        self.assertEqual(service.temp_file(upload).read_bytes(), data[:size])

    def test_connection_reset_inside_the_body(self) -> None:
        """An OSError from the server while reading the body counts as a short read."""

        class Reset(io.BytesIO):
            """A stream that breaks after its first block."""

            def read(self, size: int = -1) -> bytes:
                """Return one block, then raise like gunicorn on a reset."""
                if self.tell():
                    raise OSError("connection reset by peer")
                return super().read(min(size, 50))

        data = build_archive()
        state = self.start(data)
        response = self.put_cut(state["id"], 0, b"", state["chunk_size"], stream=Reset(data[:200]))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ImageUpload.objects.get(pk=state["id"]).received_bytes, 0)

    def test_bad_lengths_refused(self) -> None:
        """Empty chunks, chunks over chunk_size or past the end get 400."""
        data = build_archive()
        state = self.start(data)
        size = state["chunk_size"]
        for body in (b"", data[: size + 1]):
            with self.subTest(length=len(body)):
                response = self.put(state["id"], 0, body)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["retry"])
        self.assertEqual(self.put(state["id"], 0, data[:size]).status_code, 200)
        self.assertEqual(self.put(state["id"], size, data[size : 2 * size]).status_code, 200)
        response = self.put(state["id"], 2 * size, data[2 * size :] + b"extra")
        self.assertEqual(response.status_code, 400)
        response = self.put(state["id"], 0, data[:size])
        self.assertEqual(response.status_code, 409)

    def test_missing_offset(self) -> None:
        """A chunk without an offset is refused."""
        state = self.start(build_archive())
        url = reverse("images:upload_chunk", args=[state["id"]])
        response = self.client.put(url, b"abc", content_type="application/octet-stream")
        self.assertEqual(response.status_code, 400)

    def test_chunk_after_the_end_refused(self) -> None:
        """An upload verifying or done answers 409 to any chunk."""
        data = build_archive()
        upload = self.upload_all(data)
        self.assertEqual(upload.status, ImageUpload.Status.DONE)
        response = self.put(upload.pk, len(data), b"x")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["status"], "done")

    def test_unknown_upload(self) -> None:
        """404 in JSON, like the other errors of the uploader, for an upload that does not
        exist: a chunk sent to an upload purged meanwhile gets why (O9 tester note)."""
        pk = self.create("purged.tar", 10).json()["id"]
        ImageUpload.objects.filter(pk=pk).delete()
        detail = reverse("images:upload_detail", args=[pk])
        for response in (
            self.put(pk, 0, b"x"),
            self.client.get(detail),
            self.client.delete(detail),
        ):
            with self.subTest(method=response.request["REQUEST_METHOD"]):
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response["Content-Type"], "application/json")
                self.assertEqual(response.json(), {"error": GONE, "retry": False})

    def test_upload_purged_while_the_chunk_waits(self) -> None:
        """Purged between the lookup and the row lock: JSON 404, not a 500."""
        upload = ImageUpload.objects.get(pk=self.create("race.tar", 10).json()["id"])
        with mock.patch.object(service, "write_chunk", side_effect=ImageUpload.DoesNotExist):
            response = self.put(upload.pk, 0, b"x")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], GONE)


class CreateTests(UploadTestCase):
    """POST /images/uploads/: what is accepted, what is resumed."""

    def test_refused_files(self) -> None:
        """Wrong extension, empty, too large, no name, bad JSON: 400 with a message."""
        cases = [
            ("image.zip", 10, "docker save"),
            ("image.tar", 0, "empty"),
            ("image.tar", service.MAX_SIZE + 1, "larger than 20 GB"),
            ("", 10, "Choose an archive"),
        ]
        for filename, size, message in cases:
            with self.subTest(filename=filename, size=size):
                response = self.create(filename, size)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.json()["error"])
        response = self.client.post(CREATE_URL, "not json", content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ImageUpload.objects.exists())

    def test_accepted_names(self) -> None:
        """.tar, .tar.gz and .tgz; the browser path is dropped."""
        for name in ("a.tar", "b.TAR.GZ", "c.tgz", "C:\\fakepath/d.tar"):
            with self.subTest(name=name):
                self.assertEqual(self.create(name, 10).status_code, 201)
        self.assertTrue(ImageUpload.objects.filter(filename="d.tar").exists())

    def test_no_resume_across_users_or_sizes(self) -> None:
        """Only the same user's upload of the same name and size, still receiving, resumes."""
        first = self.create("ceos.tar", 100).json()
        self.assertEqual(self.create("ceos.tar", 101).status_code, 201)
        self.client.force_login(make_user("admin2", Role.ADMINISTRATOR))
        self.assertEqual(self.create("ceos.tar", 100).status_code, 201)
        self.client.force_login(self.admin)
        self.assertEqual(self.create("ceos.tar", 100).json()["id"], first["id"])
        ImageUpload.objects.filter(pk=first["id"]).update(status=ImageUpload.Status.FAILED)
        self.assertNotEqual(self.create("ceos.tar", 100).json()["id"], first["id"])

    def test_lost_temp_file_starts_again(self) -> None:
        """An upload whose temp file is gone is not resumed."""
        first = ImageUpload.objects.get(pk=self.create("ceos.tar", 100).json()["id"])
        service.temp_file(first).unlink()
        response = self.create("ceos.tar", 100)
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()["id"], first.pk)


class VerifyTests(UploadTestCase):
    """verify_upload: name and tag from the archive, refusals, supersede rule."""

    def test_gzip_archive(self) -> None:
        """A .tar.gz is read as it is."""
        upload = self.upload_all(build_archive(compress=True), "ceos.tar.gz")
        self.assertEqual(upload.status, ImageUpload.Status.DONE, upload.status_message)
        self.assertEqual(upload.image.reference, "vendors/ceos:4.35.0F")

    def test_registry_host_kept_in_the_repository(self) -> None:
        """A tag with a registry host keeps it in the repository."""
        upload = self.upload_all(build_archive(tags=["registry.example.com:5000/xrd/xrd:24.4"]))
        self.assertEqual(upload.image.repository, "registry.example.com:5000/xrd/xrd")
        self.assertEqual(upload.image.tag, "24.4")

    def test_refused_archives(self) -> None:
        """No tag, several images, not a tar: failed with the reason, temp file removed."""
        cases = [
            (build_archive(tags=[]), "no name and tag"),
            (build_archive(images=2), "holds 2 images"),
            (b"this is not a tar archive" * 300, "Not a docker save archive"),
        ]
        for data, message in cases:
            with self.subTest(message=message):
                upload = self.upload_all(data)
                self.assertEqual(upload.status, ImageUpload.Status.FAILED)
                self.assertIn(message, upload.status_message)
                self.assertFalse(service.temp_file(upload).exists())
                state = self.client.get(reverse("images:upload_detail", args=[upload.pk]))
                self.assertIn(message, state.json()["status_message"])
        self.assertFalse(Image.objects.exists())

    def test_same_image_already_in_the_library(self) -> None:
        """The live copy is kept, the uploaded file dropped."""
        live = make_image(
            "vendors/ceos", "4.35.0F", source=Image.Source.UPLOAD, image_id=f"sha256:{CONFIG}"
        )
        upload = self.upload_all(build_archive())
        self.assertEqual(upload.status, ImageUpload.Status.DONE)
        self.assertEqual(upload.image, live)
        self.assertEqual(Image.objects.count(), 1)
        self.assertEqual(list(self.store.glob("*.tar")), [])

    def test_new_image_supersedes_the_live_copy(self) -> None:
        """Another image under a live reference replaces it, as a re-pull does."""
        old = make_image("vendors/ceos", "4.35.0F", image_id=f"sha256:{OTHER_CONFIG}")
        upload = self.upload_all(build_archive())
        old.refresh_from_db()
        self.assertEqual(old.superseded_by, upload.image)
        self.assertEqual(upload.image.status, Image.Status.READY)
        self.assertTrue(upload.image.is_live)

    def test_image_already_on_a_host_is_present(self) -> None:
        """A host whose last inventory has the image counts it present at once."""
        host = make_host()
        host.inventory_images = [{"reference": "vendors/ceos:4.35.0F", "id": f"sha256:{CONFIG}"}]
        host.save(update_fields=["inventory_images"])
        with self.captureOnCommitCallbacks(execute=True):
            upload = self.upload_all(build_archive())
        self.assertTrue(HostImage.objects.get(host=host, image=upload.image).present)

    def test_skipped_unless_verifying(self) -> None:
        """The task does nothing for an upload still receiving."""
        upload_id = self.create("ceos.tar", 10).json()["id"]
        self.assertEqual(verify_upload(upload_id), "skipped")
        self.assertEqual(verify_upload(999999), "skipped")

    def test_incomplete_file(self) -> None:
        """A temp file shorter than the archive fails the upload."""
        upload = ImageUpload.objects.get(pk=self.create("ceos.tar", 10).json()["id"])
        ImageUpload.objects.filter(pk=upload.pk).update(
            status=ImageUpload.Status.VERIFYING, received_bytes=10
        )
        self.assertEqual(verify_upload(upload.pk), "failed")
        upload.refresh_from_db()
        self.assertIn("holds 0 bytes of the 10", upload.status_message)

    def test_rollback_leaves_no_archive(self) -> None:
        """The transaction of the verification rolls back after the archive moved into the
        store: the archive is removed, no ``<pk>.tar`` stays without its row (O9 note)."""
        failing = mock.patch.object(service.activity, "succeed", side_effect=RuntimeError("db"))
        with failing, self.assertLogs("apps.catalog.images.services.upload", "WARNING") as logs:
            upload = self.upload_all(build_archive())
        self.assertTrue(any("rolled back: archive" in line for line in logs.output), logs.output)
        self.assertEqual(upload.status, ImageUpload.Status.FAILED)
        self.assertFalse(Image.objects.exists())
        self.assertEqual(list(self.store.glob("*.tar")), [])
        self.assertFalse(service.temp_file(upload).exists())


class LostVerificationTests(UploadTestCase):
    """An upload left ``verifying`` by a lost task is verified again."""

    def received(self, data: bytes) -> ImageUpload:
        """Send every chunk of ``data``; the verification task is not run."""
        with self.chunked(data):
            state = self.create("ceos.tar", len(data)).json()
            size = state["chunk_size"]
            for offset in range(0, len(data), size):
                with self.captureOnCommitCallbacks(execute=True):
                    self.put(state["id"], offset, data[offset : offset + size])
        upload = ImageUpload.objects.get(pk=state["id"])
        self.assertEqual(upload.status, ImageUpload.Status.VERIFYING)
        return upload

    def test_lost_verification_queued_again(self) -> None:
        """Past the bound the task is queued again; it then adds the image."""
        upload = self.received(build_archive())
        self.delay.reset_mock()
        now = timezone.now()
        self.assertEqual(service.requeue_lost_verifications(now + timedelta(minutes=29)), [])
        self.delay.assert_not_called()
        late = now + service.VERIFY_LOST_AFTER + timedelta(minutes=1)
        self.assertEqual(service.requeue_lost_verifications(late), [upload.pk])
        self.delay.assert_called_once_with(upload.pk)
        verify_upload(upload.pk)
        upload.refresh_from_db()
        self.assertEqual(upload.status, ImageUpload.Status.DONE)

    def test_second_run_keeps_the_result_of_the_first(self) -> None:
        """A run queued again fails on the moved file: the done upload stays done."""
        upload = self.received(build_archive())

        def first_run_finished(path):
            ImageUpload.objects.filter(pk=upload.pk).update(status=ImageUpload.Status.DONE)
            raise service.UploadError("Not a docker save archive")

        with mock.patch.object(service, "read_archive", side_effect=first_run_finished):
            verify_upload(upload.pk)
        upload.refresh_from_db()
        self.assertEqual(upload.status, ImageUpload.Status.DONE)
        self.assertEqual(upload.status_message, "")


class ArchivePerRowTests(UploadTestCase):
    """Archives are named per library row."""

    def test_same_image_id_under_another_reference_keeps_both_archives(self) -> None:
        """An upload of the same image id under another reference never overwrites the first."""
        first_data = build_archive(["vendors/ceos:4.35.0F"])
        first = self.upload_all(first_data, "first.tar").image
        second_data = build_archive(["vendors/ceos:latest"])
        second = self.upload_all(second_data, "second.tar").image
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(first.image_id, second.image_id)
        self.assertEqual(first.archive_path, f"{first.pk}.tar")
        self.assertEqual(second.archive_path, f"{second.pk}.tar")
        self.assertEqual((self.store / first.archive_path).read_bytes(), first_data)
        self.assertEqual((self.store / second.archive_path).read_bytes(), second_data)


class PurgeAbandonedUploadsTests(UploadTestCase):
    """Uploads receiving with no chunk for 24 h are deleted."""

    def make(self, filename: str, age: timedelta, status=ImageUpload.Status.RECEIVING):
        """An upload with its temp file, last touched ``age`` ago."""
        upload = ImageUpload.objects.get(pk=self.create(filename, 10).json()["id"])
        ImageUpload.objects.filter(pk=upload.pk).update(
            status=status, updated_at=timezone.now() - age
        )
        return upload

    def test_abandoned_upload_deleted_with_its_file(self) -> None:
        """Receiving for more than 24 h: row and temp file gone; others kept."""
        old = self.make("old.tar", timedelta(hours=25))
        recent = self.make("recent.tar", timedelta(hours=23))
        verifying = self.make("verifying.tar", timedelta(days=3), ImageUpload.Status.VERIFYING)
        failed = self.make("failed.tar", timedelta(days=3), ImageUpload.Status.FAILED)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(purge_abandoned_uploads(), 1)
        self.assertFalse(ImageUpload.objects.filter(pk=old.pk).exists())
        self.assertFalse(service.temp_file(old).exists())
        self.assertEqual(
            set(ImageUpload.objects.values_list("pk", flat=True)),
            {recent.pk, verifying.pk, failed.pk},
        )
        self.assertTrue(service.temp_file(recent).exists())

    def test_orphan_files_older_than_a_day_deleted(self) -> None:
        """A file of .uploads/ no upload names goes once older than 24 h."""
        kept = self.make("kept.tar", timedelta(hours=1))
        folder = self.store / service.UPLOADS_DIR
        orphan, fresh = folder / "orphan.part", folder / "fresh.part"
        orphan.write_bytes(b"x")
        fresh.write_bytes(b"x")
        old = (timezone.now() - timedelta(hours=25)).timestamp()
        os.utime(orphan, (old, old))
        os.utime(service.temp_file(kept), (old, old))
        self.assertEqual(purge_abandoned_uploads(), 0)
        self.assertFalse(orphan.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(service.temp_file(kept).exists(), "named by a recent upload")

    def test_orphan_archives_older_than_a_day_deleted(self) -> None:
        """An archive ``<pk>.tar`` of the store root that no image names goes once older than
        24 h (a rollback after the move); named, fresh and other files stay (O9 note)."""
        image = make_image(source=Image.Source.UPLOAD)
        Image.objects.filter(pk=image.pk).update(archive_path=f"{image.pk}.tar")
        named = self.store / f"{image.pk}.tar"
        orphan, fresh = self.store / "999998.tar", self.store / "999999.tar"
        other = self.store / "notes.tar"
        old = (timezone.now() - timedelta(hours=25)).timestamp()
        for path in (named, orphan, fresh, other):
            path.write_bytes(b"x")
            if path is not fresh:
                os.utime(path, (old, old))
        self.assertEqual(purge_abandoned_uploads(), 0)
        self.assertFalse(orphan.exists())
        self.assertTrue(named.exists(), "named by an image")
        self.assertTrue(fresh.exists(), "maybe moved in by a transaction not committed yet")
        self.assertTrue(other.exists(), "not an archive name of the store")

    def test_no_uploads_folder(self) -> None:
        """An empty store is fine."""
        self.assertEqual(purge_abandoned_uploads(), 0)

    def test_hourly_task_scheduled(self) -> None:
        """Celery beat runs the purge every hour."""
        entry = settings.CELERY_BEAT_SCHEDULE["purge-abandoned-uploads"]
        self.assertEqual(entry["task"], purge_abandoned_uploads.name)
        self.assertEqual(purge_abandoned_uploads.name, "apps.images.tasks.purge_abandoned_uploads")
        self.assertEqual(entry["schedule"].hour, set(range(24)))


class UploadActivityTests(UploadTestCase):
    """A complete upload is an ``image_upload`` operation of the Activity.

    Regression: uploads left no trace in the Activity, and their failures no log.
    """

    def operations(self):
        """The upload operations."""
        return Operation.objects.filter(kind=Operation.Kind.IMAGE_UPLOAD)

    def test_receiving_upload_has_no_operation(self) -> None:
        """An upload still receiving (maybe abandoned) leaves nothing running."""
        self.create("ceos.tar", 10)
        self.assertFalse(self.operations().exists())

    def test_success_logged(self) -> None:
        """The operation names the user and the image, from the first chunk to the end."""
        upload = self.upload_all(build_archive())
        operation = self.operations().get()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual((operation.user, operation.image), (self.admin, upload.image))
        self.assertEqual(operation.options, {"upload": upload.pk, "filename": "ceos.tar"})
        self.assertEqual(operation.started_at, upload.created_at)
        self.assertTrue(
            operation.summary.startswith("vendors/ceos:4.35.0F added from ceos.tar: sha256:c0c0")
        )
        self.assertIn("upload of ceos.tar started", operation.log)
        self.assertIn("archive received", operation.log)

    def test_refused_archive_logged(self) -> None:
        """A refused archive fails the operation with the reason."""
        self.upload_all(build_archive(tags=[]))
        operation = self.operations().get()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertIn("Upload of ceos.tar: The archive has no name and tag", operation.summary)
        self.assertIn("failed: Upload of ceos.tar", operation.log)

    def test_same_image_logged(self) -> None:
        """An archive of the image already in the library says so."""
        live = make_image(
            "vendors/ceos", "4.35.0F", source=Image.Source.UPLOAD, image_id=f"sha256:{CONFIG}"
        )
        self.upload_all(build_archive())
        operation = self.operations().get()
        self.assertEqual(operation.image, live)
        self.assertIn("already in the library", operation.summary)

    def test_same_image_state_says_so(self) -> None:
        """The uploader is told the archive held the image already in the library.

        Regression: a repeated upload said "Added to the library as ...".
        """
        first = self.upload_all(build_archive())
        self.assertFalse(first.as_state()["already_in_library"])
        second = self.upload_all(build_archive())
        state = self.client.get(reverse("images:upload_detail", args=[second.pk])).json()
        self.assertEqual(state["image"], "vendors/ceos:4.35.0F")
        self.assertTrue(state["already_in_library"])
        self.assertEqual(Image.objects.listed().filter(reference=state["image"]).count(), 1)


class CancelTests(UploadTestCase):
    """DELETE /images/uploads/<id>."""

    def test_cancel_receiving(self) -> None:
        """A receiving upload is deleted with its temp file."""
        upload = ImageUpload.objects.get(pk=self.create("ceos.tar", 10).json()["id"])
        response = self.client.delete(reverse("images:upload_detail", args=[upload.pk]))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ImageUpload.objects.filter(pk=upload.pk).exists())
        self.assertFalse(service.temp_file(upload).exists())

    def test_cancel_after_the_end_refused(self) -> None:
        """A verifying or done upload cannot be cancelled."""
        upload = self.upload_all(build_archive())
        response = self.client.delete(reverse("images:upload_detail", args=[upload.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["status"], "done")


class DialogAndAccessTests(UploadTestCase):
    """The dialog through htmx and as a page; administrators only."""

    def test_dialog(self) -> None:
        """htmx gets the modal, a direct visit the upload page."""
        response = self.client.get(CREATE_URL, **HTMX)
        self.assertContains(response, 'id="upload-modal"')
        self.assertContains(response, "data-uploader")
        self.assertContains(response, "up to 20 GB")
        self.assertNotContains(response, "<html")
        self.assertIn("HX-Request", response["Vary"])
        page = self.client.get(CREATE_URL)
        self.assertContains(page, "<h1>Upload an image archive</h1>")
        self.assertContains(page, "js/upload.js")

    def test_dialog_without_upload_offers_close_only(self) -> None:
        """Before a file is selected: Close, no Cancel upload, no Continue in background.

        Regression: "Cancel upload" and a disabled "Continue in background" showed before any
        upload and after it ended; upload.js switches the labels while an upload runs.
        """
        response = self.client.get(CREATE_URL, **HTMX)
        html = response.content.decode()
        self.assertIn('data-upload-cancel data-idle-label="Close">Close</button>', html)
        self.assertIn("data-upload-background disabled hidden>", html)
        self.assertNotIn(">Cancel upload<", html)
        page = self.client.get(CREATE_URL)
        self.assertContains(page, 'data-idle-label="Back to images">Back to images</a>')

    def test_library_has_the_button(self) -> None:
        """The Images page opens the dialog and loads the uploader."""
        response = self.client.get(reverse("images:list"))
        self.assertContains(response, f'hx-get="{CREATE_URL}"')
        self.assertContains(response, "js/upload.js")

    def test_unfinished_upload_offered_after_reload(self) -> None:
        """An upload cut after its first chunk is listed in the dialog and the Library.

        Regression: after a reload nothing said the half-finished upload could be resumed.
        """
        data = build_archive()
        with self.chunked(data):
            state = self.create("ceos.tar", len(data)).json()
            self.put(state["id"], 0, data[: state["chunk_size"]])
        detail = reverse("images:upload_detail", args=[state["id"]])
        dialog = self.client.get(CREATE_URL, **HTMX)
        self.assertContains(dialog, "Unfinished upload")
        self.assertContains(dialog, "ceos.tar</span> stopped at")
        self.assertContains(dialog, "Select the same file: the upload resumes where it stopped.")
        self.assertContains(dialog, f'hx-delete="{detail}?in_dialog=1"')
        library = self.client.get(reverse("images:list"))
        # Regression: a <b> in a callout is a block title, it broke the sentence in three lines.
        self.assertContains(
            library, "Open <strong>Upload archive</strong> and select the same file"
        )
        self.assertNotContains(library, "<b>Upload archive</b>")
        # Another administrator does not see it; a finished upload is not listed.
        self.client.force_login(make_user("other", Role.ADMINISTRATOR))
        self.assertNotContains(self.client.get(CREATE_URL, **HTMX), "Unfinished upload")
        self.client.force_login(self.admin)
        self.upload_all(build_archive(config=OTHER_CONFIG), "other.tar")
        self.assertNotContains(self.client.get(CREATE_URL, **HTMX), "other.tar")

    def test_connection_lost_state_in_the_dialog(self) -> None:
        """The dialog has the place where the uploader shows a dropped connection."""
        dialog = self.client.get(CREATE_URL, **HTMX)
        self.assertContains(dialog, "data-upload-retry hidden")
        self.assertContains(dialog, "data-upload-retry-text")

    def test_non_admins_refused(self) -> None:
        """Lab users and viewers get 403 on every upload URL."""
        upload_id = self.create("ceos.tar", 10).json()["id"]
        urls = [
            ("get", CREATE_URL),
            ("post", CREATE_URL),
            ("get", reverse("images:upload_detail", args=[upload_id])),
            ("delete", reverse("images:upload_detail", args=[upload_id])),
            ("put", reverse("images:upload_chunk", args=[upload_id]) + "?offset=0"),
        ]
        for role in (Role.LAB_USER, Role.VIEWER):
            self.client.force_login(make_user(f"user-{role}", role))
            for method, url in urls:
                with self.subTest(role=role, method=method, url=url):
                    self.assertEqual(getattr(self.client, method)(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(CREATE_URL).status_code, 302)
        self.assertEqual(ImageUpload.objects.get(pk=upload_id).received_bytes, 0)


class UploadStatusTests(UploadTestCase):
    """``GET /images/uploads/<id>/status``: the status box once the server has the whole file,
    drawn by the server (it replaced the render, poll and finish of upload.js)."""

    def status(self, upload: ImageUpload, htmx: bool = True, **query):
        """GET the status box of ``upload``."""
        url = reverse("images:upload_status", args=[upload.pk])
        return self.client.get(url, query, **(HTMX if htmx else {}))

    def triggers(self, response) -> dict:
        """Return the events of ``HX-Trigger``."""
        return json.loads(response.get("HX-Trigger", "{}"))

    def vendor(self, status: str) -> ImageUpload:
        """A vendor file of a build in ``status``."""
        return ImageUpload.objects.create(
            filename="vjunos.qcow2", size_bytes=4096, received_bytes=4096, chunk_size=4096,
            temp_path="x", status=status, purpose=ImageUpload.Purpose.VENDOR_FILE,
            sha256="ab" * 32, uploaded_by=self.admin,
        )  # fmt: skip

    def test_verifying_asks_for_itself(self) -> None:
        """While the archive is verified: the text, and a box polling every 2 s that keeps
        ``announce``; no toast yet."""
        data = build_archive()
        with self.chunked(data):
            state = self.create("ceos.tar", len(data)).json()
            for offset in range(0, len(data), state["chunk_size"]):
                self.put(state["id"], offset, data[offset : offset + state["chunk_size"]])
        upload = ImageUpload.objects.get(pk=state["id"])
        self.assertEqual(upload.status, ImageUpload.Status.VERIFYING)
        response = self.status(upload, announce="1")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Archive received. Reading its name and tag")
        url = reverse("images:upload_status", args=[upload.pk])
        self.assertContains(response, f'hx-get="{url}?announce=1" hx-trigger="every 2s"')
        self.assertNotIn("HX-Trigger", response)
        self.assertNotContains(self.status(upload), "announce=1")

    def test_added_announces_once_asked(self) -> None:
        """Added: the last poll is a 286 with the toast and image-added; the same box drawn
        again for a dialog (no ``announce``) sends nothing."""
        upload = self.upload_all(build_archive())
        response = self.status(upload, announce="1")
        self.assertEqual(response.status_code, 286)
        self.assertContains(
            response, "Added to the library as vendors/ceos:4.35.0F.", status_code=286
        )
        self.assertContains(response, "data-upload-final", status_code=286)
        events = self.triggers(response)
        self.assertEqual(
            events["notify"],
            {"status": "success", "message": "Image added to the library: vendors/ceos:4.35.0F"},
        )
        self.assertIn("image-added", events)
        again = self.status(upload)
        self.assertEqual(again.status_code, 200)
        self.assertNotIn("HX-Trigger", again)

    def test_already_in_the_library(self) -> None:
        """The same image again: nothing added, said in the box and the toast."""
        self.upload_all(build_archive())
        second = self.upload_all(build_archive(), "again.tar")
        response = self.status(second, announce="1")
        self.assertContains(
            response, "is already in the library (same tag and image id)", status_code=286
        )
        self.assertIn("nothing was added", self.triggers(response)["notify"]["message"])

    def test_vendor_file(self) -> None:
        """A vendor file hashed: its SHA-256, and vendor-upload-ready with its id."""
        upload = self.vendor(ImageUpload.Status.DONE)
        response = self.status(upload, announce="1")
        self.assertContains(response, f"Received, SHA-256 {'ab' * 8}.", status_code=286)
        events = self.triggers(response)
        self.assertEqual(events["vendor-upload-ready"], {"id": upload.pk})
        self.assertEqual(events["notify"]["message"], "Vendor file received: vjunos.qcow2")
        self.assertNotIn("image-added", events)
        verifying = self.status(self.vendor(ImageUpload.Status.VERIFYING))
        self.assertContains(verifying, "File received. Computing its SHA-256.")

    def test_refused_and_gone(self) -> None:
        """A refused archive: its reason and an error toast; an upload gone: the GONE text."""
        upload = self.vendor(ImageUpload.Status.FAILED)
        ImageUpload.objects.filter(pk=upload.pk).update(status_message="Not a disk image.")
        response = self.status(upload, announce="1")
        self.assertContains(response, "Not a disk image.", status_code=286)
        self.assertEqual(
            self.triggers(response)["notify"],
            {"status": "error", "message": "Upload of vjunos.qcow2 failed"},
        )
        pk = upload.pk
        upload.delete()
        url = reverse("images:upload_status", args=[pk])
        response = self.client.get(url, {"announce": "1"}, **HTMX)
        self.assertContains(response, GONE, status_code=286)

    def test_outside_htmx(self) -> None:
        """Opened directly: the Images page."""
        upload = self.vendor(ImageUpload.Status.DONE)
        self.assertRedirects(self.status(upload, htmx=False), reverse("images:list"))

    def test_pages_wait_for_the_events(self) -> None:
        """The dialog has the status place, the library table reloads on image-added, the
        build dialog takes the vendor file on vendor-upload-ready."""
        self.assertContains(self.client.get(CREATE_URL, **HTMX), "data-upload-status hidden")
        library = self.client.get(reverse("images:list"))
        self.assertContains(
            library,
            'hx-target="#image-table" hx-swap="outerHTML" hx-trigger="image-added from:body"',
        )
        from django.template.loader import render_to_string

        vendor = render_to_string("image_build/partials/vendor_upload.html", {"max_vendor_gb": 1})
        self.assertIn("on 'vendor-upload-ready' from body set my value to event.detail.id", vendor)


class DiscardTests(UploadTestCase):
    """ "Discard" of an unfinished upload: an hx-delete answered with the list left."""

    def cut(self, filename: str) -> int:
        """An upload of ``filename`` cut after its first chunk; return its id."""
        data = build_archive()
        with self.chunked(data):
            state = self.create(filename, len(data)).json()
            self.put(state["id"], 0, data[: state["chunk_size"]])
        return state["id"]

    def test_discard_one_then_the_last(self) -> None:
        """The first discard leaves the other in the box, the last one empties it; a toast."""
        first, second = self.cut("a.tar"), self.cut("b.tar")
        dialog = self.client.get(CREATE_URL, **HTMX)
        url = reverse("images:upload_detail", args=[first])
        self.assertContains(
            dialog,
            f'hx-delete="{url}?in_dialog=1" hx-target="closest [data-unfinished-uploads]"',
        )
        response = self.client.delete(f"{url}?in_dialog=1", **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "b.tar")
        self.assertNotContains(response, "a.tar")
        self.assertContains(response, "Select the same file")
        self.assertIn("Unfinished upload discarded", response["HX-Trigger"])
        response = self.client.delete(reverse("images:upload_detail", args=[second]), **HTMX)
        self.assertEqual(response.content.strip(), b"")
        # Already gone (another tab): discarded all the same.
        response = self.client.delete(reverse("images:upload_detail", args=[second]), **HTMX)
        self.assertEqual(response.status_code, 200)

    def test_finished_upload_cannot_be_discarded(self) -> None:
        """An upload verified meanwhile: 204 with an error toast."""
        upload = self.upload_all(build_archive())
        response = self.client.delete(reverse("images:upload_detail", args=[upload.pk]), **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertIn("could not be discarded", response["HX-Trigger"])
