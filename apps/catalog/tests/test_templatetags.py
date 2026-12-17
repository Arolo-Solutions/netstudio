"""Tests of the catalog template filters."""

from django.test import SimpleTestCase

from apps.catalog.templatetags.catalog_ui import image_ref


class ImageRefTests(SimpleTestCase):
    """``image_ref``: break opportunities after "/" and ":", HTML escaped."""

    def test_breaks(self) -> None:
        """A <wbr> after each separator."""
        self.assertEqual(image_ref("ceos:4.34.1F"), "ceos:<wbr>4.34.1F")
        self.assertEqual(image_ref("juniper/crpd:24.4R1"), "juniper/<wbr>crpd:<wbr>24.4R1")

    def test_escaped(self) -> None:
        """The reference itself is escaped."""
        self.assertEqual(image_ref("a<b>:1"), "a&lt;b&gt;:<wbr>1")
