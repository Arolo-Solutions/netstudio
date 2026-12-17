"""Tests of the ``Registry`` and ``Image`` models."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase

from apps.catalog.models import Image, Registry
from apps.catalog.tests.images.factories import make_image, make_registry


class RegistryModelTests(TestCase):
    """Registry rules: Docker Hub by default, one default, encrypted secret."""

    def test_one_default(self) -> None:
        """A second default registry is refused by the database."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_registry(is_default=True)

    def test_url_unique(self) -> None:
        """Two registries cannot share a URL."""
        make_registry(url="quay.io")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_registry(name="Other", url="quay.io")

    def test_anonymous_without_credentials(self) -> None:
        """The database refuses credentials on an anonymous registry."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_registry(username="someone")

    def test_secret_encrypted(self) -> None:
        """The secret is stored encrypted and decrypts back."""
        registry = make_registry(auth=Registry.Auth.TOKEN, username="pull", secret="glpat-xyz")
        registry.refresh_from_db()
        self.assertNotIn("glpat-xyz", registry.secret_encrypted)
        self.assertEqual(registry.get_secret(), "glpat-xyz")
        self.assertEqual(registry.auth_summary, "Token · pull")

    def test_clean_requires_credentials(self) -> None:
        """An authenticated registry needs a user and a secret."""
        registry = Registry(name="R", url="r.example.com", auth=Registry.Auth.BASIC)
        with self.assertRaises(ValidationError) as caught:
            registry.clean()
        self.assertEqual(set(caught.exception.message_dict), {"username", "secret"})

    def test_clean_anonymous_drops_credentials(self) -> None:
        """Anonymous clears the user and the secret."""
        registry = make_registry(auth=Registry.Auth.BASIC, username="u", secret="p")
        registry.auth = Registry.Auth.ANONYMOUS
        registry.clean()
        self.assertEqual((registry.username, registry.secret_encrypted), ("", ""))

    def test_record_test(self) -> None:
        """A test result is saved with its time."""
        registry = make_registry()
        registry.record_test(False, "Login refused by registry.example.com")
        registry.refresh_from_db()
        self.assertIs(registry.last_test_ok, False)
        self.assertIsNotNone(registry.last_test_at)

    def test_delete_keeps_images(self) -> None:
        """Images pulled from a deleted registry stay in the library."""
        registry = make_registry()
        image = make_image(registry=registry)
        registry.delete()
        image.refresh_from_db()
        self.assertIsNone(image.registry)


class ImageModelTests(TestCase):
    """Image rules: reference, live images, superseded copies."""

    def test_reference_from_repository_and_tag(self) -> None:
        """``reference`` is ``repository:tag``, kept on update."""
        image = make_image(repository="ghcr.io/nokia/srlinux", tag="25.7.1")
        self.assertEqual(image.reference, "ghcr.io/nokia/srlinux:25.7.1")
        image.tag = "25.7.2"
        image.save(update_fields=["tag"])
        image.refresh_from_db()
        self.assertEqual(image.reference, "ghcr.io/nokia/srlinux:25.7.2")

    def test_short_id(self) -> None:
        """The list shows the algorithm and 12 hex digits."""
        self.assertEqual(make_image().short_id, "sha256:a1a1a1a1a1a1")
        self.assertEqual(make_image(tag="x", image_id="").short_id, "")

    def test_live_reference_unique(self) -> None:
        """Two ready live copies of one reference are refused."""
        make_image()
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_image()

    def test_supersede(self) -> None:
        """A re-pull runs beside the live copy, then replaces it."""
        old = make_image()
        new = make_image(status=Image.Status.PULLING, image_id="sha256:" + "b2" * 32)
        old.supersede(new)
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual(old.superseded_by, new)
        self.assertFalse(old.is_live)
        self.assertEqual(new.status, Image.Status.READY)
        self.assertEqual(list(Image.objects.live()), [new])

    def test_newer_copy_protected(self) -> None:
        """The live copy cannot go before the copies it replaced; after them it can."""
        old = make_image()
        new = make_image(status=Image.Status.PULLING, image_id="sha256:" + "b2" * 32)
        old.supersede(new)
        with self.assertRaises(ProtectedError):
            new.delete()
        old.delete()
        new.delete()
        self.assertFalse(Image.objects.exists())

    def test_supersede_other_reference_refused(self) -> None:
        """Only a copy of the same reference can replace an image."""
        with self.assertRaises(ValueError):
            make_image().supersede(make_image(tag="other"))
