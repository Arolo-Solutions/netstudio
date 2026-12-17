"""Tests of the library figures (``apps.catalog.images.services.library``)."""

from django.test import TestCase

from apps.catalog.images.services import library
from apps.catalog.models import Registry
from apps.catalog.tests.images.factories import make_image, make_registry


class RegistriesWithCountsTests(TestCase):
    """The registry list of the Images page."""

    def test_default_first_then_by_name(self) -> None:
        """The aggregate keeps the order of the page: default registry, then by name."""
        zulu = make_registry("Zulu", "zulu.example.com")
        make_registry("Bravo", "bravo.example.com")
        make_registry("Alpha", "alpha.example.com")
        Registry.objects.update(is_default=False)
        make_registry("Mike", "mike.example.com", is_default=True)
        make_image("zulu.example.com/a", "1", registry=zulu)
        names = [r.name for r in library.registries_with_counts()]
        self.assertEqual(names[0], "Mike")
        self.assertEqual(names[1:], sorted(names[1:]))
        self.assertLess(names.index("Alpha"), names.index("Bravo"))
        counts = {r.name: r.live_images for r in library.registries_with_counts()}
        self.assertEqual(counts["Zulu"], 1)
