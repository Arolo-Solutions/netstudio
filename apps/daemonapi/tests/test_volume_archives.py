"""The tar of a volume during a lab move, through the daemon API."""

import shutil
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings

from apps.daemonapi.tests.helpers import bearer, post
from apps.hosts.tests.helpers import enroll
from apps.labs.models import NodeVolume, VolumeArchive
from apps.labs.services import volume_archives as archives
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.operations.models import Job, Operation

DATA = b"0123456789abcdefghij"


class VolumeArchiveTests(TestCase):
    """The source host uploads, the target host downloads, while each holds its job."""

    def setUp(self) -> None:
        """Two online hosts, a lab with one volume on the first, a move with its archive."""
        self.store = Path(tempfile.mkdtemp(prefix="ns-test-store-"))
        self.addCleanup(shutil.rmtree, self.store, True)
        store = override_settings(IMAGE_STORE=self.store, IMAGE_ACCEL_REDIRECT=False)
        store.enable()
        self.addCleanup(store.disable)
        self.source, self.target, self.other = (
            make_host("lab-a"),
            make_host("lab-b"),
            make_host("lab-c"),
        )
        for host in (self.source, self.target, self.other):
            enroll(host)
        lab = make_lab(make_user("alice"), self.source)
        volume = NodeVolume.objects.create(
            lab=lab, name="data", path="/data", docker_name=f"netstudio-{lab.pk}-1"
        )
        self.operation = Operation.objects.create(
            kind=Operation.Kind.LAB_MOVE, lab=lab, host=self.source
        )
        self.archive = archives.new_archive(self.operation, volume, self.source, self.target)
        self.archive.chunk_size = 8
        self.archive.save(update_fields=["chunk_size"])
        self.export_job = self.job(self.source, Job.Type.VOLUME_EXPORT)
        self.import_job = self.job(self.target, Job.Type.VOLUME_IMPORT, Job.Status.QUEUED)
        self.url = f"/daemon/v1/volume-archives/{self.archive.pk}"

    def job(self, host, job_type, status=Job.Status.RUNNING) -> Job:
        """A job of the move naming the archive."""
        return Job.objects.create(
            operation=self.operation,
            host=host,
            type=job_type,
            status=status,
            payload={"archive_id": self.archive.pk},
            sequence=self.operation.jobs.count(),
        )

    def start(self, size: int = len(DATA), host=None):
        """POST the start of the upload."""
        return post(
            self.client,
            f"volume-archives/{self.archive.pk}",
            {"size_bytes": size},
            host or self.source,
        )

    def put(self, offset: int, data: bytes, host=None):
        """PUT one chunk at ``offset``."""
        return self.client.put(
            f"{self.url}?offset={offset}",
            data,
            content_type="application/octet-stream",
            headers=bearer(host or self.source),
        )

    def upload_all(self) -> None:
        """Upload DATA in chunks of 8 bytes, as the daemon does."""
        state = self.start().json()
        while state["status"] == "receiving":
            offset = state["received_bytes"]
            response = self.put(offset, DATA[offset : offset + state["chunk_size"]])
            self.assertEqual(response.status_code, 200, response.content)
            state = response.json()

    def hold_import(self) -> None:
        """The export ended, the target host holds its import job."""
        Job.objects.filter(pk=self.export_job.pk).update(status=Job.Status.SUCCEEDED)
        Job.objects.filter(pk=self.import_job.pk).update(status=Job.Status.CLAIMED)

    def test_upload_then_download(self) -> None:
        """Chunks in order, the state ``done`` at the end, then a download with Range."""
        response = self.start()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            {k: response.json()[k] for k in ("received_bytes", "chunk_size", "status")},
            {"received_bytes": 0, "chunk_size": 8, "status": "receiving"},
        )
        self.upload_all()
        self.archive.refresh_from_db()
        self.assertEqual(self.archive.status, VolumeArchive.Status.RECEIVED)
        self.assertEqual(archives.archive_file(self.archive).read_bytes(), DATA)
        # The answer to the last chunk was lost: asking again says it is all in.
        again = self.start()
        self.assertEqual((again.status_code, again.json()["status"]), (200, "done"))

        self.hold_import()
        whole = self.client.get(self.url, headers=bearer(self.target))
        self.assertEqual(whole.status_code, 200)
        self.assertEqual(b"".join(whole.streaming_content), DATA)
        part = self.client.get(self.url, headers={**bearer(self.target), "Range": "bytes=12-"})
        self.assertEqual(part.status_code, 206)
        self.assertEqual(b"".join(part.streaming_content), DATA[12:])

    def test_accel_redirect_behind_caddy(self) -> None:
        """Behind Caddy, the download is an X-Accel-Redirect into the store."""
        self.upload_all()
        self.hold_import()
        with override_settings(IMAGE_ACCEL_REDIRECT=True):
            response = self.client.get(self.url, headers=bearer(self.target))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["X-Accel-Redirect"].endswith(self.archive_path()))

    def archive_path(self) -> str:
        """The file of the archive, relative to the store."""
        self.archive.refresh_from_db()
        return self.archive.temp_path

    def test_only_the_host_holding_its_job(self) -> None:
        """Each side reaches the archive only while it holds its own job."""
        self.assertEqual(self.start(host=self.target).status_code, 404)
        self.assertEqual(self.start(host=self.other).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 401)
        self.upload_all()
        # The target host does not hold its import job yet; the source host never downloads.
        self.assertEqual(self.client.get(self.url, headers=bearer(self.target)).status_code, 404)
        self.assertEqual(self.client.get(self.url, headers=bearer(self.source)).status_code, 404)
        self.hold_import()
        self.assertEqual(self.start().status_code, 404)
        self.assertEqual(self.client.get(self.url, headers=bearer(self.other)).status_code, 404)
        self.assertEqual(self.client.get(self.url, headers=bearer(self.target)).status_code, 200)

    def test_download_waits_for_the_whole_archive(self) -> None:
        """A tar not received in full is not served."""
        self.start()
        self.put(0, DATA[:8])
        self.hold_import()
        self.assertEqual(self.client.get(self.url, headers=bearer(self.target)).status_code, 404)

    def test_chunk_refusals(self) -> None:
        """Wrong offset: 409 with the state; too long: 400; nothing written."""
        self.start()
        conflict = self.put(4, DATA[4:12])
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["received_bytes"], 0)
        self.assertEqual(self.put(0, DATA[:9]).status_code, 400)
        self.assertEqual(self.start(size=0).status_code, 400)
        self.archive.refresh_from_db()
        self.assertEqual(self.archive.received_bytes, 0)

    def test_restart_with_another_size(self) -> None:
        """A start with another size begins again from 0, in a new file."""
        self.start()
        self.put(0, DATA[:8])
        first = archives.archive_file(self.archive_path_row())
        response = self.start(size=10)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["received_bytes"], 0)
        self.assertFalse(first.exists())

    def archive_path_row(self) -> VolumeArchive:
        """The archive as stored."""
        return VolumeArchive.objects.get(pk=self.archive.pk)

    def test_delete_archive_removes_the_file(self) -> None:
        """The end of a move deletes the row and the tar."""
        self.upload_all()
        path = archives.archive_file(self.archive_path_row())
        archives.delete_archive(self.archive_path_row())
        self.assertFalse(path.exists())
        self.assertFalse(VolumeArchive.objects.filter(pk=self.archive.pk).exists())
