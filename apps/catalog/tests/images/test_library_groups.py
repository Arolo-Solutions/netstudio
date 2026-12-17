"""Several tags per repository in the Library."""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.images.services import library
from apps.catalog.models import Image
from apps.catalog.tests.images.factories import make_image, make_user

LIST_URL = reverse("images:list")


class TagOrderTests(TestCase):
    """Newest tag first: versions compared number by number, moving tags first."""

    def test_order(self) -> None:
        """``7.10`` after ``7.9``, ``latest`` before the versions."""
        tags = ["7.4.5", "latest", "7.10.0", "7.9.1", "7.6.7"]
        ordered = sorted(tags, key=library.tag_sort_key, reverse=True)
        self.assertEqual(ordered, ["latest", "7.10.0", "7.9.1", "7.6.7", "7.4.5"])
        self.assertGreater(library.tag_sort_key("4.35.3F"), library.tag_sort_key("4.34.1F"))
        self.assertGreater(library.tag_sort_key("24.4R2"), library.tag_sort_key("24.4R1"))


class GroupTests(TestCase):
    """``group_by_repository``."""

    def test_groups(self) -> None:
        """Repositories by name, tags newest first, sums and unions."""
        old = make_image("vrnetlab/fortinet_fortigate", "7.4.5", size_bytes=10)
        new = make_image("vrnetlab/fortinet_fortigate", "7.6.7", size_bytes=20)
        failed = make_image(
            "vrnetlab/fortinet_fortigate", "7.6.8", status=Image.Status.FAILED, size_bytes=5
        )
        nginx = make_image("nginx", "1")
        images = list(Image.objects.listed())
        for image in images:
            image.used_by = 1
            image.present_on = ["lab-host-2"] if image.pk == old.pk else []
            image.older_on = ["lab-host-1"] if image.pk == new.pk else []
        groups = library.group_by_repository(images)
        self.assertEqual(
            [group.repository for group in groups], ["nginx", "vrnetlab/fortinet_fortigate"]
        )
        single, forti = groups
        self.assertFalse(single.is_group)
        self.assertEqual(single.newest.pk, nginx.pk)
        self.assertTrue(forti.is_group)
        self.assertEqual([image.pk for image in forti.images], [failed.pk, new.pk, old.pk])
        self.assertEqual(forti.size_bytes, 30)  # the failed tag has no archive
        self.assertEqual(forti.used_by, 3)
        self.assertEqual(forti.present_on, ["lab-host-1", "lab-host-2"])
        self.assertTrue(forti.needs_attention)
        self.assertEqual(forti.sources, ["registry"])

    def test_same_tag_order_by_date(self) -> None:
        """Equal version keys: the last added first."""
        first = make_image("acme/x", "v1")
        second = make_image("acme/x", "V1")
        Image.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(days=1))
        groups = library.group_by_repository(list(Image.objects.listed()))
        self.assertEqual([image.pk for image in groups[0].images], [second.pk, first.pk])


class TableTests(TestCase):
    """The Library table: one row per repository, its tags on expand."""

    def setUp(self) -> None:
        """Two tags of one repository and a single image; an administrator."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        self.old = make_image("vrnetlab/fortinet_fortigate", "7.4.5")
        self.new = make_image("vrnetlab/fortinet_fortigate", "7.6.7")
        self.nginx = make_image("nginx", "1.29-alpine")

    def test_repository_row(self) -> None:
        """The repository row, closed; each tag a row of its own with its actions."""
        html = self.client.get(LIST_URL).content.decode()
        self.assertIn('data-repo="vrnetlab/fortinet_fortigate"', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn('<span class="badge--soft">2 tags</span>', html)
        self.assertIn('newest <span class="ns-mono">7.6.7</span>', html)
        self.assertLess(
            html.index(f'id="image-{self.new.pk}"'), html.index(f'id="image-{self.old.pk}"')
        )
        self.assertIn(
            f'<tr class="p2-row ns-tag-row" id="image-{self.new.pk}" '
            'data-group="vrnetlab/fortinet_fortigate" hidden>',
            html,
        )
        self.assertIn(f'aria-label="Delete {self.old.reference}"', html)
        # A repository with one tag stays a plain row.
        self.assertIn(f'<tr class="p2-row" id="image-{self.nginx.pk}">', html)
        self.assertEqual(html.count("ns-repo-row"), 1)

    def test_open_on_search(self) -> None:
        """A search opens the groups it matches."""
        html = self.client.get(LIST_URL, {"q": "forti"}).content.decode()
        self.assertIn('aria-expanded="true"', html)
        self.assertNotIn('data-group="vrnetlab/fortinet_fortigate" hidden', html)

    def test_open_when_a_tag_needs_attention(self) -> None:
        """An update available on one tag opens its repository."""
        Image.objects.filter(pk=self.old.pk).update(update_available=True)
        html = self.client.get(LIST_URL).content.decode()
        self.assertIn('ns-repo-row open"', html)
