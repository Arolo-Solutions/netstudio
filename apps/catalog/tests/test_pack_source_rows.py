"""The lines of the source page and the groups of the Packs page (pure, no database)."""

from django.test import SimpleTestCase

from apps.catalog.models import Pack, PackSource
from apps.catalog.services.pack_sources import folder_rows, group_by_source


class FolderRowsTests(SimpleTestCase):
    def test_every_folder_with_its_pack_then_the_gone_ones_sorted(self) -> None:
        alpha = Pack(name="Alpha", folder="a")
        old = Pack(name="Old", folder="old")
        rows = folder_rows(["", "a", "b"], [alpha, old])
        self.assertEqual(
            [(r.folder, r.pack, r.found) for r in rows],
            [("", None, True), ("a", alpha, True), ("b", None, True), ("old", old, False)],
        )

    def test_an_unreadable_repository_keeps_the_added_packs(self) -> None:
        alpha = Pack(name="Alpha", folder="a")
        self.assertEqual([(r.folder, r.found) for r in folder_rows([], [alpha])], [("a", False)])


class GroupBySourceTests(SimpleTestCase):
    def test_packs_under_their_source_kept_ones_last_empty_sources_kept(self) -> None:
        one, two = PackSource(pk=1, name="one"), PackSource(pk=2, name="two")
        in_one, kept = Pack(name="p", source_id=1), Pack(name="k")
        groups = group_by_source([{"pack": in_one}, {"pack": kept}], [one, two])
        self.assertEqual(
            [(g.source, [r["pack"] for r in g.rows]) for g in groups],
            [(one, [in_one]), (two, []), (None, [kept])],
        )

    def test_no_kept_group_without_kept_packs(self) -> None:
        one = PackSource(pk=1, name="one")
        self.assertEqual([g.source for g in group_by_source([], [one])], [one])
