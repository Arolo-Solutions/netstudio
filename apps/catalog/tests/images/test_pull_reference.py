"""Pull of an image named by its reference: the studio button for an image the library lacks."""

import json
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.images.services import registry as client
from apps.catalog.images.services.crud import ImageCrud
from apps.catalog.models import DOCKER_HUB_URL, Image, Registry
from apps.catalog.tests.images.factories import make_registry, make_user
from apps.catalog.tests.images.test_browse import private_registry
from apps.core.errors import Conflict, Forbidden, Invalid

TAGS = {
    "library/postgres": ["18-alpine", "17-alpine"],
    "vendors/ceos": ["4.35.3F"],
}


class PullReferenceTests(TestCase):
    """The registries are tried for a bare name, the named one for a full reference."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a lab user, Docker Hub and a private registry."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.lab_user = make_user("ana", Role.LAB_USER)
        cls.hub = Registry.objects.get(url=DOCKER_HUB_URL)
        cls.private = make_registry("Arolo", "registry.example.com")

    def setUp(self) -> None:
        """Mock the registries and clear the browse cache."""
        cache.clear()
        patcher = mock.patch.object(
            client, "TRANSPORT", private_registry(tags=TAGS, anonymous_ok=True)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_bare_name_is_looked_for_in_the_declared_registries(self) -> None:
        """``postgres:18-alpine`` goes to Docker Hub as ``library/postgres``."""
        result = ImageCrud(self.admin).pull_reference("postgres:18-alpine")
        self.assertEqual(result.registry, self.hub)
        self.assertEqual(result.image.status, Image.Status.PULLING)
        self.assertEqual(result.image.tag, "18-alpine")

    def test_a_named_registry_is_the_only_one(self) -> None:
        """The host of the reference picks its registry; an undeclared host says so."""
        result = ImageCrud(self.admin).pull_reference("registry.example.com/vendors/ceos:4.35.3F")
        self.assertEqual(result.registry, self.private)
        with self.assertRaises(Conflict) as refused:
            ImageCrud(self.admin).pull_reference("quay.io/srl-labs/network-multitool:latest")
        self.assertEqual(refused.exception.code, "no_registry")
        self.assertEqual(refused.exception.details, {"host": "quay.io"})
        self.assertIn("not declared", refused.exception.message)

    def test_not_found_names_the_registries_tried(self) -> None:
        """No registry has the tag: the message lists them."""
        with self.assertRaises(Conflict) as refused:
            ImageCrud(self.admin).pull_reference("postgres:99")
        self.assertEqual(refused.exception.code, "not_found")
        self.assertIn(self.hub.name, refused.exception.message)

    def test_a_registry_whose_last_test_failed_is_skipped(self) -> None:
        """Docker Hub, failed its test: only the others are tried."""
        Registry.objects.filter(pk=self.hub.pk).update(last_test_ok=False)
        with self.assertRaises(Conflict) as refused:
            ImageCrud(self.admin).pull_reference("postgres:18-alpine")
        self.assertNotIn(self.hub.name, refused.exception.details["tried"])

    def test_already_being_pulled(self) -> None:
        """A second request while the pull runs is a 409 ``busy``."""
        ImageCrud(self.admin).pull_reference("postgres:18-alpine")
        with self.assertRaises(Conflict) as refused:
            ImageCrud(self.admin).pull_reference("postgres:18-alpine")
        self.assertEqual(refused.exception.code, "busy")

    def test_administrators_only_and_a_reference_is_needed(self) -> None:
        """A lab user is refused; an empty reference is a 422."""
        with self.assertRaises(Forbidden):
            ImageCrud(self.lab_user).pull_reference("postgres:18-alpine")
        with self.assertRaises(Invalid):
            ImageCrud(self.admin).pull_reference("")

    def test_where_a_pull_stands(self) -> None:
        """The studio follows the pull it started with a box htmx reads every 2 s (was
        studio/editor.js watchPull): the bytes received while it pulls, then the end, which stops
        the polling (286) with a toast and ``pull-ended``; administrators only."""
        self.client.force_login(self.admin)
        started = self.client.post(
            reverse("images:pull_reference"),
            json.dumps({"reference": "postgres:18-alpine"}),
            content_type="application/json",
        ).json()
        url = reverse("images:pull_status", args=[started["image"]])
        image = Image.objects.filter(pk=started["image"])
        pulling = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(pulling.status_code, 200)
        self.assertContains(pulling, "Pulling…</button>")
        self.assertNotIn("HX-Trigger", pulling)
        image.update(size_bytes=12_900_000)
        self.assertContains(self.client.get(url, HTTP_HX_REQUEST="true"), "Pulling… 12.3\xa0MB")
        image.update(status=Image.Status.READY, size_bytes=5_000_000)
        ready = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(ready.status_code, 286)
        self.assertEqual(
            json.loads(ready["HX-Trigger"]),
            {
                "pull-ended": {"ok": True},
                "notify": {"status": "success", "message": "postgres:18-alpine is in the library."},
            },
        )
        image.update(status=Image.Status.FAILED, status_message="No space left")
        failed = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(failed.status_code, 286)
        self.assertEqual(
            json.loads(failed["HX-Trigger"]),
            {
                "pull-ended": {"ok": False},
                "notify": {
                    "status": "error",
                    "message": "Pull of postgres:18-alpine failed: No space left",
                },
            },
        )
        image.update(status_message="")
        failed = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertIn("failed: see the Images page.", failed["HX-Trigger"])
        # Opened directly, the Images page.
        self.assertRedirects(self.client.get(url), reverse("images:list"))
        self.assertEqual(
            self.client.get(reverse("images:pull_status", args=[99999])).status_code, 404
        )
        self.client.force_login(self.lab_user)
        with self.assertLogs("django.request", level="WARNING"):
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_the_json_endpoint(self) -> None:
        """The studio posts the reference and gets ``{ok, reference, registry}`` or a ``code``."""
        url = reverse("images:pull_reference")
        self.client.force_login(self.admin)
        answer = self.client.post(
            url, json.dumps({"reference": "postgres:18-alpine"}), content_type="application/json"
        )
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(
            answer.json(),
            {
                "ok": True,
                "image": Image.objects.get(reference="postgres:18-alpine").pk,
                "reference": "postgres:18-alpine",
                "registry": "Docker Hub",
            },
        )
        again = self.client.post(
            url, json.dumps({"reference": "postgres:18-alpine"}), content_type="application/json"
        )
        self.assertEqual((again.status_code, again.json()["code"]), (409, "busy"))
        bad = self.client.post(url, "not json", content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        self.client.force_login(self.lab_user)
        with self.assertLogs("django.request", level="WARNING"):
            refused = self.client.post(url, "{}", content_type="application/json")
        self.assertEqual(refused.status_code, 403)
