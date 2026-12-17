"""Kind defaults of the template form: values read from containerlab, image of the
library the kind proposes, and the page that carries them."""

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.images.services.platform import Platform
from apps.catalog.models.template import IF_MAX_LIMIT, NO_EXTRACTION_KINDS, Template
from apps.catalog.services.kind_defaults import KIND_DEFAULTS, form_defaults, kind_images
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_user


def _platform(vendor: str, os: str) -> Platform:
    return Platform(vendor=vendor, os=os, source="name")


class KindDefaultsTests(SimpleTestCase):
    def test_every_kind_of_the_form_has_values_the_model_accepts(self) -> None:
        self.assertEqual(set(KIND_DEFAULTS), set(Template.Kind.values))
        for kind, values in KIND_DEFAULTS.items():
            with self.subTest(kind=kind):
                self.assertIn(values["category"], Template.Category.values)
                self.assertIn(values["if_start"], (0, 1))
                self.assertIn("{n}", values["if_pattern"])
                self.assertLessEqual(values.get("if_max", 1), IF_MAX_LIMIT)
                if kind in NO_EXTRACTION_KINDS:
                    self.assertFalse(values["config_extraction"])

    def test_values_from_containerlab(self) -> None:
        srl = KIND_DEFAULTS["nokia_srlinux"]
        self.assertEqual(
            (srl["if_pattern"], srl["clab_type"], srl["credentials_password"]),
            ("e1-{n}", "ixr-d2l", "NokiaSrl1!"),
        )
        self.assertEqual(KIND_DEFAULTS["cisco_xrd"]["if_start"], 0)
        self.assertNotIn("cpu", srl, "a container kind sets no CPU: the form keeps its own")
        self.assertFalse(KIND_DEFAULTS["fortinet_fortigate"]["config_extraction"])

    def test_fortigate_fits_an_evaluation_license(self) -> None:
        """1 vCPU and 2 GB (above, an evaluation license stays Invalid and FortiOS blocks its
        API) and a password FortiOS 7.6 accepts (with admin the vrnetlab bootstrap loops)."""
        fortigate = KIND_DEFAULTS["fortinet_fortigate"]
        self.assertEqual((fortigate["cpu"], fortigate["memory_gb"]), ("1", "2"))
        self.assertEqual(
            (fortigate["credentials_username"], fortigate["credentials_password"]),
            ("admin", "NetStudio#2026"),
        )

    def test_routeros_from_vrnetlab(self) -> None:
        """eth{n} from 1 (ether1 is the management port), the 31 NICs of launch.py, 1 vCPU,
        512 MB around the 256 MB VM, admin / admin, extraction on."""
        routeros = KIND_DEFAULTS["mikrotik_ros"]
        self.assertEqual(
            (routeros["vendor"], routeros["category"], routeros["if_pattern"]),
            ("MikroTik", Template.Category.ROUTER, "eth{n}"),
        )
        self.assertEqual((routeros["if_start"], routeros["if_max"]), (1, 31))
        self.assertEqual((routeros["cpu"], routeros["memory_gb"]), ("1", "0.5"))
        self.assertEqual(
            (routeros["credentials_username"], routeros["credentials_password"]),
            ("admin", "admin"),
        )
        self.assertTrue(routeros["config_extraction"])
        self.assertEqual(form_defaults({}, {})["mikrotik_ros"]["category"], "router")

    def test_generic_vm_from_vrnetlab(self) -> None:
        """eth{n} from 1 (eth0 is the management port), the 16 NICs of launch.py, drawn as a
        server, 2 vCPU and 4 GB around the 2 GB VM, clab / clab@123, no extraction (forced
        off)."""
        generic_vm = KIND_DEFAULTS["generic_vm"]
        self.assertEqual(
            (generic_vm["vendor"], generic_vm["category"], generic_vm["if_pattern"]),
            ("Canonical", Template.Category.ROUTER, "eth{n}"),
        )
        self.assertEqual((generic_vm["if_start"], generic_vm["if_max"]), (1, 16))
        self.assertEqual(generic_vm["netmap_type"], Template.NetmapType.SERVER)
        self.assertEqual(form_defaults({}, {})["generic_vm"]["netmap_type"], "server")
        self.assertIs(type(form_defaults({}, {})["generic_vm"]["netmap_type"]), str)
        self.assertEqual((generic_vm["cpu"], generic_vm["memory_gb"]), ("2", "4"))
        self.assertEqual(
            (generic_vm["credentials_username"], generic_vm["credentials_password"]),
            ("clab", "clab@123"),
        )
        self.assertFalse(generic_vm["config_extraction"])
        self.assertIn("generic_vm", NO_EXTRACTION_KINDS)
        self.assertEqual(form_defaults({}, {})["generic_vm"]["console_command"], "")

    def test_the_newest_library_image_of_the_kind_is_proposed(self) -> None:
        platforms = {
            "ghcr.io/nokia/srlinux:25.7.1": _platform("Nokia", "SR Linux"),
            "ghcr.io/nokia/srlinux:25.10.1": _platform("Nokia", "SR Linux"),
            "ceos:4.34.1F": _platform("Arista", "cEOS"),
        }
        kinds = {"nokia_srlinux": ("Nokia", "SR Linux"), "cisco_xrd": ("Cisco", "XRd")}
        self.assertEqual(
            kind_images(platforms, kinds), {"nokia_srlinux": "ghcr.io/nokia/srlinux:25.10.1"}
        )
        defaults = form_defaults(platforms, kinds)
        self.assertEqual(
            defaults["nokia_srlinux"]["default_image"], "ghcr.io/nokia/srlinux:25.10.1"
        )
        self.assertNotIn("default_image", defaults["cisco_xrd"])
        self.assertEqual(defaults["linux"]["category"], "app")


class KindDefaultsPageTests(TestCase):
    def test_the_template_page_shows_the_kind_marks(self) -> None:
        """A saved template shows "kind" on the fields equal to its kind."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        template = make_template()
        page = self.client.get(reverse("templates:detail", args=[template.pk]))
        self.assertContains(page, 'id="kind-note"')
        self.assertIn("if_pattern", page.context["marks"])
        self.assertContains(page, 'class="ct-kind-mark"')
