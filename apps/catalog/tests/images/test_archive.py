"""Layers read from a stored archive for the daemon."""

from apps.catalog.images.services.archive import archive_file, diff_ids
from apps.daemonapi.tests.helpers import LAYERS, stored_image
from apps.daemonapi.tests.test_images import StoreTestCase


class DiffIdsTests(StoreTestCase):
    """``diff_ids`` reads ``rootfs.diff_ids`` from the archive config."""

    def test_layers(self) -> None:
        """The layer list of the archive, in order."""
        image = stored_image(self.store)
        self.assertEqual(diff_ids(image), LAYERS)
        self.assertEqual(archive_file(image), (self.store / image.archive_path).resolve())

    def test_unreadable(self) -> None:
        """Not a tar, no archive, not ready: no layers."""
        broken = stored_image(self.store, "redis", "8", image_id="sha256:" + "7c" * 32)
        (self.store / broken.archive_path).write_bytes(b"not a tar")
        self.assertEqual(diff_ids(broken), [])
        broken.archive_path = ""
        self.assertEqual(diff_ids(broken), [])
        failed = stored_image(self.store, "alpine", "3", image_id="sha256:" + "8d" * 32)
        failed.status = failed.Status.FAILED
        self.assertEqual(diff_ids(failed), [])
