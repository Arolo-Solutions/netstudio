"""Sending images to hosts and removing them: operations and job payloads."""

from django.test import override_settings

from apps.daemonapi.tests.helpers import LAYERS, stored_image
from apps.daemonapi.tests.test_images import StoreTestCase
from apps.hosts.tests.helpers import enroll, make_host
from apps.operations.models import Job, Operation
from apps.operations.services import (
    ImageTransferRefused,
    check_send,
    remove_image,
    send_image,
)


@override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.com/")
class SendImageTests(StoreTestCase):
    """``send_image``: one ``image_push`` operation with an ``images.ensure`` job."""

    def setUp(self) -> None:
        """An image in the library."""
        super().setUp()
        self.image = stored_image(self.store)

    def test_payload(self) -> None:
        """The job carries what the daemon needs to download, check and load the image."""
        operation = send_image(self.image, self.host)
        self.assertEqual(operation.kind, Operation.Kind.IMAGE_PUSH)
        self.assertEqual(operation.image, self.image)
        self.assertEqual(operation.host, self.host)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.IMAGES_ENSURE)
        self.assertEqual(
            job.payload,
            {
                "images": [
                    {
                        "id": self.image.pk,
                        "reference": "nginx:1.29-alpine",
                        "image_id": self.image.image_id,
                        "layers": LAYERS,
                        "size_bytes": self.image.size_bytes,
                        "url": f"https://netstudio.example.com/daemon/v1/images/{self.image.pk}/archive",
                    }
                ]
            },
        )

    def test_reused_while_active(self) -> None:
        """A second push of the same image to the same host reuses the queued one."""
        first = send_image(self.image, self.host)
        self.assertEqual(send_image(self.image, self.host), first)
        other = make_host("lab-host-2")

        enroll(other)
        self.assertNotEqual(send_image(self.image, other), first)
        first.finish(Operation.Status.FAILED, "lost")
        self.assertNotEqual(send_image(self.image, self.host), first)

    def test_refused(self) -> None:
        """No archive, no daemon, not enough free disk: refused with a message."""
        (self.store / self.image.archive_path).unlink()
        with self.assertRaisesMessage(ImageTransferRefused, "has no archive"):
            send_image(self.image, self.host)
        image = stored_image(self.store, "redis", "8", image_id="sha256:" + "7c" * 32)
        with self.assertRaisesMessage(ImageTransferRefused, "has no daemon"):
            send_image(image, make_host("lab-host-3"))
        self.host.facts = {**self.host.facts, "disk_free_bytes": 100}
        self.host.save()
        with self.assertRaisesMessage(ImageTransferRefused, "does not fit on lab-host-1"):
            check_send(image, self.host)
        self.assertFalse(Operation.objects.exists())


class RemoveImageTests(StoreTestCase):
    """``remove_image``: one ``image_remove`` operation with an ``images.remove`` job."""

    def test_payload_and_reuse(self) -> None:
        """No download URL; a removal still queued is reused."""
        image = stored_image(self.store)
        operation = remove_image(image, self.host)
        self.assertEqual(operation.kind, Operation.Kind.IMAGE_REMOVE)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.IMAGES_REMOVE)
        self.assertEqual(
            job.payload,
            {
                "images": [
                    {
                        "id": image.pk,
                        "reference": "nginx:1.29-alpine",
                        "image_id": image.image_id,
                        "layers": LAYERS,
                    }
                ]
            },
        )
        self.assertEqual(remove_image(image, self.host), operation)

    def test_no_daemon(self) -> None:
        """A host without daemon is refused."""
        image = stored_image(self.store)
        with self.assertRaises(ImageTransferRefused):
            remove_image(image, make_host("lab-host-2"))
