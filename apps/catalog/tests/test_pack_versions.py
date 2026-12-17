"""Packs versioned in their own Git, phase 1: the models and the ``legacy`` version."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.catalog.models import Pack, PackSource, PackVersion
from apps.catalog.services import packs as service


class PackSourceTests(TestCase):
    """A source serves ``run_git`` like a lab remote, and keeps its secret encrypted."""

    def test_secret_is_encrypted_and_label_names_the_source(self) -> None:
        source = PackSource.objects.create(name="packs", url="git@example.com:t/packs.git")
        source.set_secret("tok-123")
        source.save()
        source.refresh_from_db()
        self.assertNotIn("tok-123", source.secret_encrypted)
        self.assertEqual(source.get_secret(), "tok-123")
        self.assertTrue(source.has_secret)
        self.assertEqual(source.git_label, f"pack source {source.pk}")
        self.assertEqual(source.default_ref, "main")

    def test_two_packs_share_one_source_in_two_folders(self) -> None:
        source = PackSource.objects.create(name="packs", url="https://example.com/p.git")
        a = Pack.objects.create(name="A", source=source, folder="a")
        b = Pack.objects.create(name="B", source=source, folder="b")
        self.assertEqual(set(source.packs.all()), {a, b})


class PackVersionTests(TestCase):
    """A version is one commit of a pack, unique per pack."""

    def test_one_version_per_commit_and_pack(self) -> None:
        pack = Pack.objects.create(name="P")
        PackVersion.objects.create(pack=pack, commit="a" * 40, refs=["v1"])
        with self.assertRaises(IntegrityError), transaction.atomic():
            PackVersion.objects.create(pack=pack, commit="a" * 40)
        other = Pack.objects.create(name="Q")
        PackVersion.objects.create(pack=other, commit="a" * 40)

    def test_short_and_legacy(self) -> None:
        pack = Pack.objects.create(name="P")
        v = PackVersion.objects.create(pack=pack, commit="0123456789abcdef" * 2 + "01234567")
        self.assertEqual(v.short, "0123456789")
        self.assertFalse(v.is_legacy)
        legacy = service.legacy_version(pack)
        self.assertTrue(legacy.is_legacy)
        self.assertEqual(legacy.short, "legacy")
        self.assertEqual(service.legacy_version(pack), legacy, "made once")

    def test_a_lab_pack_without_commit_has_no_pin(self) -> None:
        from apps.labs.models import LabPack

        self.assertIsNone(LabPack(ref="main").pin)
        self.assertEqual(LabPack(ref="v1", commit="a" * 40).pin, {"ref": "v1", "commit": "a" * 40})


class LegacyVersionTests(TestCase):
    """Saving a pack and its files keeps the ``legacy`` version up to date."""

    def test_save_pack_and_files_follow_in_the_legacy_version(self) -> None:
        pack = Pack(name="P", steps=[{"type": "wait", "container": "c"}])
        service.save_pack(pack)
        legacy = pack.versions.get(commit=PackVersion.LEGACY)
        self.assertEqual(legacy.steps, pack.steps)
        pack.steps = [{"type": "wait", "container": "d"}]
        service.save_pack(pack)
        legacy.refresh_from_db()
        self.assertEqual(legacy.steps, [{"type": "wait", "container": "d"}])
        file, _ = service.put_file(pack, "a.json", b"{}")
        self.assertEqual(file.version, legacy)
        self.assertEqual(list(legacy.files.all()), [file])

    def test_bad_steps_still_refused_and_no_version_made(self) -> None:
        pack = Pack(name="P", steps=[{"type": "nope"}])
        with self.assertRaises(ValidationError):
            service.save_pack(pack)
        self.assertFalse(PackVersion.objects.exists())
