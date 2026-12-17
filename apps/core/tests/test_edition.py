"""The edition: Core alone, or the one of an installed add-on package."""

import sys
import tempfile
from importlib.metadata import distributions
from pathlib import Path
from unittest import mock, skipUnless

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase
from django.urls import Resolver404, resolve

from apps.api.mcp.tools import BY_NAME
from apps.core.edition import GROUP, Edition, load_edition
from apps.core.tests.test_settings import load


class LoadEditionTests(SimpleTestCase):
    """``load_edition`` with real packages, installed in a folder of ``sys.path``."""

    def setUp(self) -> None:
        """Put an empty folder first on ``sys.path``, the only one searched for editions: the
        tests also run with a real add-on package installed."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        patcher = mock.patch.object(sys, "path", [folder.name, *sys.path])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("apps.core.edition.entry_points", self.entry_points)
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry_points(self, group: str) -> list:
        """Return the entry points of ``group`` of the packages of the folder."""
        found = distributions(path=[str(self.folder)])
        return [point for package in found for point in package.entry_points.select(group=group)]

    def install(self, name: str, code: str) -> None:
        """Install a package ``name`` whose module holds ``code`` and whose edition is EDITION."""
        (self.folder / f"{name}.py").write_text(code)
        self.addCleanup(sys.modules.pop, name, None)
        info = self.folder / f"{name}-1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
        (info / "entry_points.txt").write_text(f"[{GROUP}]\n{name} = {name}:EDITION\n")

    def test_core_without_a_package(self) -> None:
        """No package: Core, with no app of its own and no host limit."""
        self.assertEqual(load_edition(), Edition(name="Core", apps=(), max_hosts=1))

    def test_package_sets_the_edition(self) -> None:
        """The settings take the edition of the package and add its apps after NetStudio's."""
        self.install(
            "ns_edition_ok",
            "from apps.core.edition import Edition\n"
            "EDITION = Edition(name='Test', apps=('ns_edition_ok',), max_hosts=3)\n",
        )
        loaded = load()
        self.assertEqual(loaded["EDITION"].name, "Test")
        self.assertEqual(loaded["EDITION"].max_hosts, 3)
        core = [app for app in settings.INSTALLED_APPS if app not in settings.EDITION.apps]
        self.assertEqual(loaded["INSTALLED_APPS"], [*core, "ns_edition_ok"])

    def test_package_adds_settings(self) -> None:
        """Lists are added to those of Core, dictionaries merged, other values set."""
        self.install(
            "ns_edition_settings",
            "from apps.core.edition import Edition\n"
            "EDITION = Edition(settings='ns_edition_settings.values')\n"
            "def values(env):\n"
            "    return {'AUTHENTICATION_BACKENDS': ['x.Backend'], 'TEST_SOURCE': 'x',\n"
            "            'CELERY_BEAT_SCHEDULE': {'x': {'task': 'x', 'schedule': 1.0}}}\n",
        )
        loaded = load()
        self.assertEqual(loaded["AUTHENTICATION_BACKENDS"][-1], "x.Backend")
        self.assertIn(
            "django.contrib.auth.backends.ModelBackend", loaded["AUTHENTICATION_BACKENDS"]
        )
        self.assertLess({"x", "sync-gateway"}, set(loaded["CELERY_BEAT_SCHEDULE"]))
        self.assertEqual(loaded["TEST_SOURCE"], "x")

    def test_two_packages_are_refused(self) -> None:
        """Two editions stop the start, with both names."""
        for name in ("ns_edition_a", "ns_edition_b"):
            self.install(name, "from apps.core.edition import Edition\nEDITION = Edition()\n")
        with self.assertRaisesMessage(
            ImproperlyConfigured, "ns_edition_a:EDITION, ns_edition_b:EDITION"
        ):
            load_edition()

    def test_broken_package_stops_the_start(self) -> None:
        """A package that fails to import, or gives something else, is not taken for Core."""
        cases = {
            "ns_edition_import": ("import ns_no_such_module\n", "cannot be loaded"),
            "ns_edition_missing": ("", "cannot be loaded"),
            "ns_edition_type": ("EDITION = 'Enterprise'\n", "is not a NetStudio Edition"),
        }
        for name, (code, message) in cases.items():
            with self.subTest(name):
                self.install(name, code)
                with self.assertRaisesMessage(ImproperlyConfigured, message):
                    load_edition()
                (self.folder / f"{name}-1.0.dist-info" / "entry_points.txt").unlink()


@skipUnless(settings.EDITION.name == "Core", "another edition is installed")
class CoreEditionTests(SimpleTestCase):
    """What Core leaves to an add-on package."""

    def test_no_move_to_another_host(self) -> None:
        """Core has no page, REST route or MCP tool that moves a lab."""
        for path in ("/labs/1/move", "/labs/1/move/checks", "/api/v1/labs/1/move"):
            with self.subTest(path), self.assertRaises(Resolver404):
                resolve(path)
        self.assertNotIn("move_lab", BY_NAME)
        self.assertEqual(settings.EDITION.lab_menu, ())
