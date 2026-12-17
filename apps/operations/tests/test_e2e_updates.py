"""Fake host scenario of the image updates at start.

The router image of the lab comes from a registry that gives a fake newer digest for its tag
(``httpx.MockTransport``); the pull runs with the fake skopeo. The user ticks the update in the
start dialog: the Celery task (run in the test thread at the commit) pulls the new copy, then
creates the jobs; the fake daemon of ``tests/fakedaemon/lab-lifecycle.yaml`` loads the new copy
and deploys the lab. Tagged ``e2e``: ``make e2e-fake``.
"""

from unittest import mock

from django.test import override_settings, tag
from django.urls import reverse

from apps.catalog.images.services import registry as client
from apps.catalog.models import Image, Registry
from apps.catalog.tests.images.test_pull import FakeSkopeoMixin
from apps.catalog.tests.images.test_update import NEW, OLD, manifest_registry
from apps.labs.models import Lab
from apps.labs.tests.topology_data import SRL_IMAGE
from apps.operations.models import Job, Operation
from apps.operations.tasks import check_image_updates
from apps.operations.tests.test_e2e_labs import FakeHostTestCase

#: Repository path and tag of the router image of the lab in its registry.
SRL_TAG = "nokia/srlinux:25.7.1"


@tag("e2e")
class ImageUpdateAtStartTests(FakeSkopeoMixin, FakeHostTestCase):
    """Start with a newer version in the registry, chosen in the start dialog."""

    def setUp(self) -> None:
        """The router image comes from ``ghcr.io``, pulled with the digest ``OLD``."""
        super().setUp()
        image = Image.objects.get(reference=SRL_IMAGE)
        Registry.objects.filter(url="ghcr.io").update(name="GitHub")
        image.registry = Registry.objects.get(url="ghcr.io")
        image.manifest_digest = OLD
        image.save()
        self.old = image
        transport = mock.patch.object(client, "TRANSPORT", manifest_registry({SRL_TAG: NEW}))
        transport.start()
        self.addCleanup(transport.stop)
        # The worker: the task runs in the test thread when the start commits.
        worker = mock.patch(
            "apps.operations.tasks.check_image_updates.delay", side_effect=check_image_updates
        )
        worker.start()
        self.addCleanup(worker.stop)

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1")
    def test_update_chosen_in_the_dialog(self) -> None:
        """The dialog lists the update; the start pulls it and the host loads the new copy."""
        self.client.force_login(self.user)
        url = reverse("labs:start", args=[self.lab.pk])
        dialog = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertContains(dialog, "1 image has a newer version in its registry")

        with self.env(digest=NEW, config="v2"):
            response = self.client.post(
                url, {"pull_updates": "on", "update": [SRL_IMAGE]}, HTTP_HX_REQUEST="true"
            )
        self.assertEqual(response.status_code, 204)
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.LAB_START)
        lab = self.finish(operation)

        new = Image.objects.live().get(reference=SRL_IMAGE)
        self.assertNotEqual(new.pk, self.old.pk)
        self.assertEqual(new.manifest_digest, NEW)
        ensure = operation.jobs.get(type=Job.Type.IMAGES_ENSURE)
        self.assertEqual(ensure.status, Job.Status.SUCCEEDED)
        self.assertEqual([entry["id"] for entry in ensure.payload["images"]], [new.pk])
        self.assertIn(f"updates: {SRL_IMAGE} has a newer version, pulling", operation.log)
        self.assertIn(f"updates: {SRL_IMAGE} updated in the library", operation.log)
        self.assertIn("containerlab deploy dc-fabric", operation.log)
        self.assertEqual(lab.state, Lab.State.DEGRADED)
