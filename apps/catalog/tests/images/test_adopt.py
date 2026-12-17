"""Adoption of the archives of the image store that no image names (``services.adopt``).

The store is a temporary folder; the archives are the ``docker save`` lookalikes of the upload
tests. Each test ages the orphans past ``MIN_AGE`` unless it checks the fresh ones.
"""

import io
import os
import shutil
import tempfile
import time
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.catalog.images.services.adopt import ADOPT_DIR, MIN_AGE, ORPHANS_DIR, adopt_archives
from apps.catalog.models import Image, Registry
from apps.catalog.tests.images.factories import make_image
from apps.catalog.tests.images.test_upload import CONFIG, OTHER_CONFIG, build_archive

AROLO = "registry.arolo-solutions.com"


class AdoptTests(TestCase):
    """``adopt_archives`` on a temporary image store."""

    def setUp(self) -> None:
        """An empty store, the image store of the settings while the test runs."""
        self.store = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.store, ignore_errors=True)
        patcher = override_settings(IMAGE_STORE=str(self.store))
        patcher.enable()
        self.addCleanup(patcher.disable)

    def orphan(self, name: str, data: bytes, age: int = MIN_AGE + 60) -> Path:
        """Write the archive ``name`` in the store root, ``age`` seconds old."""
        path = self.store / name
        path.write_bytes(data)
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def test_adopted_with_its_registry(self) -> None:
        """An orphan of a declared registry becomes a ready image of that registry, under the
        name of its new row; one of an undeclared host is an upload."""
        registry, _ = Registry.objects.get_or_create(url=AROLO, defaults={"name": "Arolo"})
        self.orphan("7.tar", build_archive([f"{AROLO}/netos/ceos:4.35.3F"]))
        self.orphan("12.tar", build_archive(["lab.example.net/xrd:25.4.2"], config=OTHER_CONFIG))
        report = adopt_archives()
        self.assertEqual(
            sorted(report.adopted), ["lab.example.net/xrd:25.4.2", f"{AROLO}/netos/ceos:4.35.3F"]
        )
        ceos = Image.objects.get(reference=f"{AROLO}/netos/ceos:4.35.3F")
        self.assertEqual(
            (ceos.status, ceos.source, ceos.registry, ceos.image_id),
            (Image.Status.READY, Image.Source.REGISTRY, registry, f"sha256:{CONFIG}"),
        )
        self.assertEqual(ceos.archive_path, f"{ceos.pk}.tar")
        self.assertTrue((self.store / ceos.archive_path).is_file())
        self.assertGreater(ceos.size_bytes, 0)
        xrd = Image.objects.get(reference="lab.example.net/xrd:25.4.2")
        self.assertEqual((xrd.source, xrd.registry), (Image.Source.UPLOAD, None))
        self.assertEqual(
            sorted(path.name for path in self.store.glob("*.tar")),
            sorted([ceos.archive_path, xrd.archive_path]),
        )
        self.assertEqual(list((self.store / ADOPT_DIR).iterdir()), [])

    def test_new_row_never_overwrites_an_orphan(self) -> None:
        """Rows created by the adoption take the names 1.tar, 2.tar...: an orphan of that name
        not handled yet is not overwritten (all orphans move aside first)."""
        self.orphan("2.tar", build_archive(["a.example.net/one:1"]))
        self.orphan("1.tar", build_archive(["a.example.net/two:2"], config=OTHER_CONFIG))
        adopt_archives()
        ids = dict(Image.objects.values_list("reference", "image_id"))
        self.assertEqual(
            ids,
            {
                "a.example.net/one:1": f"sha256:{CONFIG}",
                "a.example.net/two:2": f"sha256:{OTHER_CONFIG}",
            },
        )
        for image in Image.objects.all():
            with self.subTest(image=image.reference):
                self.assertEqual(
                    (self.store / image.archive_path).read_bytes(),
                    build_archive(
                        [image.reference],
                        config=image.image_id.removeprefix("sha256:"),
                    ),
                )

    def test_named_and_fresh_archives_left_alone(self) -> None:
        """An archive an image names, or a fresh one (a transaction not committed yet), stays."""
        image = make_image("a.example.net/one", "1")
        named = self.orphan(f"{image.pk}.tar", build_archive(["a.example.net/one:1"]))
        Image.objects.filter(pk=image.pk).update(archive_path=named.name)
        fresh = self.orphan("99.tar", build_archive(["a.example.net/fresh:1"]), age=5)
        report = adopt_archives()
        self.assertEqual(report.adopted, [])
        self.assertTrue(named.is_file())
        self.assertTrue(fresh.is_file())

    def test_already_in_the_library(self) -> None:
        """Same reference and image id as a ready image: the orphan is deleted."""
        make_image("a.example.net/one", "1", image_id=f"sha256:{CONFIG}")
        orphan = self.orphan("8.tar", build_archive(["a.example.net/one:1"]))
        report = adopt_archives()
        self.assertEqual(report.duplicates, ["a.example.net/one:1"])
        self.assertFalse(orphan.exists())
        self.assertEqual(Image.objects.count(), 1)

    def test_kept_aside(self) -> None:
        """Another image under a reference of the library, or not an archive: kept in
        .orphans/, never deleted."""
        make_image("a.example.net/one", "1", image_id=f"sha256:{OTHER_CONFIG}")
        self.orphan("8.tar", build_archive(["a.example.net/one:1"]))
        self.orphan("9.tar", b"not a tar")
        report = adopt_archives()
        self.assertEqual(sorted(report.kept_aside), ["8.tar", "9.tar"])
        self.assertEqual(
            sorted(path.name for path in (self.store / ORPHANS_DIR).iterdir()), ["8.tar", "9.tar"]
        )
        self.assertEqual(Image.objects.count(), 1)

    def test_adoption_cut_short_is_resumed(self) -> None:
        """A file left in .adopt/ by a start that stopped is adopted at the next one."""
        (self.store / ADOPT_DIR).mkdir()
        (self.store / ADOPT_DIR / "3.tar").write_bytes(build_archive(["a.example.net/one:1"]))
        self.assertEqual(adopt_archives().adopted, ["a.example.net/one:1"])

    def test_command(self) -> None:
        """``manage.py adopt_image_archives`` prints what it adopted and the counts."""
        self.orphan("4.tar", build_archive(["a.example.net/one:1"]))
        out = io.StringIO()
        call_command("adopt_image_archives", stdout=out)
        self.assertIn("adopted a.example.net/one:1", out.getvalue())
        self.assertIn("1 adopted, 0 already in the library, 0 kept in .orphans/", out.getvalue())

    def test_no_store(self) -> None:
        """A store that does not exist yet: nothing to do."""
        shutil.rmtree(self.store)
        self.assertEqual(
            str(adopt_archives()), "0 adopted, 0 already in the library, 0 kept in .orphans/"
        )
