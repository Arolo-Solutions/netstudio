"""Static files of a deployed server: names with the hash of the content
(apps/core/staticstorage.py)."""

import json
import re
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles.storage import HashedFilesMixin
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.core.staticstorage import SOURCE_MAP, HashedStaticStorage, without_source_maps

HASHED = {"BACKEND": "apps.core.staticstorage.HashedStaticStorage"}


class PatternTests(SimpleTestCase):
    def test_no_source_map_rule_is_left(self):
        kept = without_source_maps(HashedFilesMixin.patterns)
        self.assertNotIn(SOURCE_MAP, str(kept))

    def test_the_other_rules_stay(self):
        kept = dict(without_source_maps(HashedFilesMixin.patterns))
        self.assertIn("*.css", kept)
        self.assertIn("url", str(kept["*.css"]))
        self.assertNotIn("*.js", kept)

    def test_the_storage_rewrites_the_module_imports(self):
        self.assertTrue(HashedStaticStorage.support_js_module_import_aggregation)


class SettingsTests(SimpleTestCase):
    def test_the_tests_read_static_directly(self):
        self.assertFalse(settings.STATIC_HASHED)
        self.assertEqual(
            settings.STORAGES["staticfiles"]["BACKEND"],
            "django.contrib.staticfiles.storage.StaticFilesStorage",
        )


class CollectTests(SimpleTestCase):
    """`collectstatic` runs at each start of a deployed server (deploy/entrypoint.sh): a file of
    static/ that names a missing file would stop it."""

    def collect(self, root: str) -> dict:
        storages = {**settings.STORAGES, "staticfiles": HASHED}
        with override_settings(STORAGES=storages, STATIC_ROOT=root):
            call_command("collectstatic", "--noinput", verbosity=0)
        return json.loads((Path(root) / "staticfiles.json").read_text())["paths"]

    def test_every_file_of_static_gets_a_hashed_name(self):
        with tempfile.TemporaryDirectory() as root:
            paths = self.collect(root)
            self.assertRegex(paths["css/app.css"], r"^css/app\.[0-9a-f]{12}\.css$")
            self.assertTrue((Path(root) / paths["css/app.css"]).is_file())

    def test_a_studio_module_imports_the_hashed_modules(self):
        with tempfile.TemporaryDirectory() as root:
            paths = self.collect(root)
            main = (Path(root) / paths["js/studio/main.js"]).read_text()
            editor = Path(paths["js/studio/editor.js"]).name
            self.assertIn(f'from "./{editor}"', main)
            self.assertNotIn("./editor.js", main)

    def test_a_font_is_named_by_its_hashed_name(self):
        with tempfile.TemporaryDirectory() as root:
            paths = self.collect(root)
            fonts = (Path(root) / paths["css/arolo-fonts.css"]).read_text()
            self.assertNotRegex(fonts, r"url\([^)]*latin-300\.woff2")


class PageTests(TestCase):
    """A page rendered by a deployed server names only files `collectstatic` wrote."""

    def test_the_login_page_names_hashed_files_that_exist(self):
        storages = {**settings.STORAGES, "staticfiles": HASHED}
        with (
            tempfile.TemporaryDirectory() as root,
            override_settings(STORAGES=storages, STATIC_ROOT=root),
        ):
            call_command("collectstatic", "--noinput", verbosity=0)
            html = self.client.get(reverse("accounts:login")).content.decode()
            names = re.findall(r'(?:href|src)="/static/([^"]+)"', html)
            self.assertTrue(names)
            for name in names:
                self.assertRegex(name, r"\.[0-9a-f]{12}\.[a-z0-9]+$")
                self.assertTrue((Path(root) / name).is_file(), name)
