"""Tests of the catalog models: the rules of templates, images and registries."""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase

from apps.catalog.models import Template, TemplateVolume
from apps.catalog.models.template import is_valid_if_pattern
from apps.catalog.models.template_volume import is_valid_mount_path
from apps.catalog.tests.helpers import EmptyCatalogTestCase, make_template

APP = Template.Category.APP


class PatternTests(SimpleTestCase):
    """Interface patterns and mount paths."""

    def test_if_pattern(self) -> None:
        """``{n}`` exactly once, no spaces or other braces."""
        for pattern in ("e1-{n}", "eth{n}", "port{n}", "Gi0-0-0-{n}", "{n}", "ge-0/0/{n}"):
            self.assertTrue(is_valid_if_pattern(pattern), pattern)
        for pattern in ("port", "eth{n}{n}", "eth {n}", "eth{m}", "e{n}}", ""):
            self.assertFalse(is_valid_if_pattern(pattern), pattern)

    def test_mount_path(self) -> None:
        """Absolute, normalised, not ``/``, no colon or space (Docker volume syntax)."""
        for path in ("/data", "/var/lib/grafana", "/usr/share/nginx/html"):
            self.assertTrue(is_valid_mount_path(path), path)
        for path in ("/", "data", "/data/", "/a/../b", "/a b", "/a:b", ""):
            self.assertFalse(is_valid_mount_path(path), path)

    def test_display(self) -> None:
        """CPU and memory without trailing zeros, no exponent."""
        template = Template(cpu=Decimal("10.00"), memory_mb=256, if_pattern="eth{n}")
        self.assertEqual(template.cpu_display, "10")
        self.assertEqual(template.memory_display, "0.25")
        self.assertEqual(template.interface_name(3), "eth3")

    def test_interface_numbers_from_if_start(self) -> None:
        """XRd numbers from 0: position 1 is Gi0-0-0-0 (containerlab cisco_xrd)."""
        template = Template(if_pattern="Gi0-0-0-{n}", if_start=0, if_max=16)
        self.assertEqual(template.interface_name(1), "Gi0-0-0-0")
        self.assertEqual(template.interface_name(template.if_max), "Gi0-0-0-15")


class TemplateTests(EmptyCatalogTestCase):
    """Slug, category rules, constraints, license."""

    def test_slug_set_once(self) -> None:
        """The slug comes from the name at creation and does not follow a rename."""
        template = make_template()
        self.assertEqual(template.slug, "nokia-sr-linux")
        template.name = "SR Linux"
        template.save()
        template.refresh_from_db()
        self.assertEqual(template.slug, "nokia-sr-linux")

    def test_clean_category_options(self) -> None:
        """Apps have no extraction; only apps may allow any image."""
        app = Template(name="Linux", category=APP, config_extraction=True, allow_any_image=True)
        app.clean()
        self.assertFalse(app.config_extraction)
        self.assertTrue(app.allow_any_image)
        router = Template(name="R", category="router", allow_any_image=True)
        router.clean()
        self.assertFalse(router.allow_any_image)

    def test_clean_kind_without_extraction(self) -> None:
        """Kinds the daemon does not extract (kinds.go) have extraction forced off."""
        for kind in ("linux", "generic_vm"):
            template = Template(name="R", category="router", kind=kind, config_extraction=True)
            template.clean()
            self.assertFalse(template.config_extraction, kind)
            self.assertFalse(template.supports_extraction, kind)
        for kind in ("nokia_srlinux", "cisco_xrd"):
            router = Template(name="S", category="router", kind=kind, config_extraction=True)
            router.clean()
            self.assertTrue(router.config_extraction, kind)

    def test_clean_bad_pattern(self) -> None:
        """The error shows on ``if_pattern``."""
        template = Template(name="F", category="firewall", if_pattern="port")
        with self.assertRaises(ValidationError) as ctx:
            template.clean()
        self.assertIn("if_pattern", ctx.exception.message_dict)

    def test_volumes_only_on_apps(self) -> None:
        """A non-app with volumes is refused, stored ones or those being saved."""
        app = make_template(
            "Web", APP, "linux", "nginx:1.29-alpine", volumes=({"name": "html", "path": "/h"},)
        )
        app.category = "router"
        with self.assertRaises(ValidationError) as ctx:
            app.clean()
        self.assertIn("category", ctx.exception.message_dict)
        app.pending_volumes = []
        app.clean()
        router = Template(name="R", category="router")
        router.pending_volumes = [{"name": "data", "path": "/data"}]
        with self.assertRaises(ValidationError):
            router.clean()

    def test_volume_clean(self) -> None:
        """``TemplateVolume.clean()`` refuses router templates and bad paths."""
        router = make_template()
        volume = TemplateVolume(template=router, name="data", path="data")
        with self.assertRaises(ValidationError) as ctx:
            volume.clean()
        self.assertEqual(set(ctx.exception.message_dict), {"template", "path"})

    def test_constraints(self) -> None:
        """CPU, memory, interface count and category options are enforced in the database."""
        template = make_template()
        for field, value in (
            ("cpu", Decimal(0)),
            ("memory_mb", 0),
            ("if_max", 0),
            ("if_start", 2),
            ("allow_any_image", True),
        ):
            setattr(template, field, value)
            with (
                self.subTest(field=field),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                template.save()
            template.refresh_from_db()

    def test_license_encrypted(self) -> None:
        """The license is stored encrypted and read back only through ``get_license``."""
        template = make_template()
        template.set_license("LICENSE-KEY-123", "fgt.lic")
        template.save()
        template.refresh_from_db()
        self.assertTrue(template.has_license)
        self.assertNotIn("LICENSE-KEY-123", template.license_encrypted)
        self.assertEqual(template.get_license(), "LICENSE-KEY-123")
        self.assertEqual(template.license_filename, "fgt.lic")
        template.set_license("", "")
        self.assertFalse(template.has_license)
        self.assertEqual(template.license_filename, "")

    def test_allowed_references_and_enabled(self) -> None:
        """The default image comes first; ``enabled()`` drops disabled templates."""
        template = make_template(images=("ghcr.io/nokia/srlinux:24.10.1",))
        self.assertEqual(
            template.allowed_references(),
            ["ghcr.io/nokia/srlinux:25.7.1", "ghcr.io/nokia/srlinux:24.10.1"],
        )
        make_template("Off", enabled=False)
        self.assertEqual(list(Template.objects.enabled()), [template])
