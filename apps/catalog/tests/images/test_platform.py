"""Vendor and OS / model of the images."""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.images.services import platform
from apps.catalog.models import Template
from apps.catalog.tests.helpers import drop_shipped, make_template
from apps.catalog.tests.images.factories import make_image, make_user

HTMX = {"HTTP_HX_REQUEST": "true"}
LIST_URL = reverse("images:list")


class FromRepositoryTests(TestCase):
    """Known repository names."""

    def test_names(self) -> None:
        """vrnetlab names, public images, the registry host left out, unknown names."""
        cases = {
            "ghcr.io/nokia/srlinux": ("Nokia", "SR Linux"),
            "registry.arolo-solutions.com/netos/ceos": ("Arista", "cEOS"),
            "ios-xr/xrd-control-plane": ("Cisco", "XRd"),
            "vrnetlab/cisco_n9kv": ("Cisco", "N9Kv"),
            "vrnetlab/cisco_c8000v": ("Cisco", "C8000V"),
            "vrnetlab/fortinet_fortigate": ("Fortinet", "FortiGate"),
            "vrnetlab/paloalto_pa-vm": ("Palo Alto", "PAN-OS"),
            "vrnetlab/mikrotik_routeros": ("MikroTik", "RouterOS"),
            "acme/mikrotik-chr": ("MikroTik", "RouterOS"),
            "juniper/crpd": ("Juniper", "cRPD"),
            "nginx": ("Linux", "nginx"),
            "registry.arolo-solutions.com/prelude/prelude-collector": (
                "Arolo",
                "Prelude Collector",
            ),
            "registry.arolo-solutions.com/prelude/prelude-maestro": ("Arolo", "Prelude Maestro"),
            "registry.arolo-solutions.com/prelude/prelude-other": ("Arolo", "Prelude"),
        }
        for repository, expected in cases.items():
            with self.subTest(repository=repository):
                self.assertEqual(platform.from_repository(repository), expected)
        self.assertIsNone(platform.from_repository("acme/widget"))
        # A registry host is not searched: "arolo-solutions" holds no known name anyway, but
        # a host named after a product must not match.
        self.assertIsNone(platform.from_repository("ceos.example.com/acme/widget"))


class PlatformsTests(TestCase):
    """The order of the sources: image, other tag, template kind, name, linux, unknown."""

    def setUp(self) -> None:
        """No shipped template: each test names the ones it needs."""
        drop_shipped()

    def platform_of(self, image) -> platform.Platform:
        """Return the platform of one image."""
        return platform.platforms([image])[image.pk]

    def test_template_kind_wins_over_the_name(self) -> None:
        """A template of kind cisco_n9kv makes an oddly named image a Cisco N9Kv."""
        image = make_image("acme/nexus-lab", "1")
        make_template("Nexus", kind=Template.Kind.CISCO_N9KV, default_image=image.reference)
        found = self.platform_of(image)
        self.assertEqual((found.vendor, found.os, found.source), ("Cisco", "N9Kv", "template"))

    def test_routeros_kind(self) -> None:
        """A template of kind mikrotik_ros makes its image a MikroTik RouterOS."""
        image = make_image("acme/chr-lab", "7.16.2")
        make_template("CHR", kind=Template.Kind.MIKROTIK_ROS, default_image=image.reference)
        found = self.platform_of(image)
        self.assertEqual(
            (found.vendor, found.os, found.source), ("MikroTik", "RouterOS", "template")
        )

    def test_allowed_image_counts(self) -> None:
        """An allowed image of a template takes its kind too."""
        image = make_image("acme/box", "2")
        make_template(
            "Arista",
            kind=Template.Kind.ARISTA_CEOS,
            default_image="x:1",
            images=("acme/box:2",),
        )
        self.assertEqual(self.platform_of(image).os, "cEOS")

    def test_linux_kind_falls_back_to_the_name(self) -> None:
        """An app template says nothing: the name gives nginx; else "Linux"."""
        nginx = make_image("nginx", "1")
        other = make_image("acme/tool", "1")
        for image in (nginx, other):
            make_template(
                f"App {image.pk}",
                category=Template.Category.APP,
                kind=Template.Kind.LINUX,
                default_image=image.reference,
                port_forwards=(),
            )
        self.assertEqual(self.platform_of(nginx).os, "nginx")
        self.assertEqual(
            (self.platform_of(other).vendor, self.platform_of(other).os), ("Linux", "Linux")
        )

    def test_unknown(self) -> None:
        """No template, no known name."""
        found = self.platform_of(make_image("acme/widget", "1"))
        self.assertTrue(found.is_unknown)
        self.assertEqual(found.source, "unknown")

    def test_admin_values(self) -> None:
        """Values set on the image win, field by field; other tags of the repository follow."""
        one = make_image("acme/widget", "1", vendor="Acme", os_model="WidgetOS")
        two = make_image("acme/widget", "2")
        half = make_image("ghcr.io/nokia/srlinux", "25.7.1", vendor="Nokia (lab)")
        found = platform.platforms([one, two, half])
        self.assertEqual((found[one.pk].vendor, found[one.pk].source), ("Acme", "image"))
        self.assertEqual((found[two.pk].os, found[two.pk].source), ("WidgetOS", "tag"))
        self.assertEqual((found[half.pk].vendor, found[half.pk].os), ("Nokia (lab)", "SR Linux"))

    def test_derived_leaves_out_own_values(self) -> None:
        """The dialog placeholders: what the image would show without its own values."""
        image = make_image("ghcr.io/nokia/srlinux", "25.7.1", vendor="X", os_model="Y")
        found = platform.derived(image)
        self.assertEqual((found.vendor, found.os, found.source), ("Nokia", "SR Linux", "name"))

    def test_choices_and_filter(self) -> None:
        """Choices sorted with Unknown last; the filter keeps the matching images."""
        images = platform.with_platform(
            [
                make_image("acme/widget", "1"),
                make_image("juniper/crpd", "1"),
                make_image("nginx", "1"),
            ]
        )
        vendors, oses = platform.platform_choices(images)
        self.assertEqual(vendors, ["Juniper", "Linux", "Unknown"])
        self.assertEqual(oses, ["cRPD", "nginx", "Unknown"])
        kept = platform.filter_platform(images, "Juniper", "")
        self.assertEqual([image.reference for image in kept], ["juniper/crpd:1"])
        self.assertEqual(platform.filter_platform(images, "Linux", "cRPD"), [])

    def test_supersede_keeps_the_values(self) -> None:
        """A pull again keeps what the administrator set."""
        old = make_image("acme/widget", "1", vendor="Acme", os_model="WidgetOS")
        newer = make_image("acme/widget", "1", status="pulling")
        old.supersede(newer)
        newer.refresh_from_db()
        self.assertEqual((newer.vendor, newer.os_model), ("Acme", "WidgetOS"))


class LibraryColumnsTests(TestCase):
    """Columns and filters of the Library tab."""

    def setUp(self) -> None:
        """An administrator, three images."""
        drop_shipped()
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        self.crpd = make_image("juniper/crpd", "24.4R1")
        self.srl = make_image("ghcr.io/nokia/srlinux", "25.7.1")
        self.widget = make_image("acme/widget", "1")

    def test_columns_and_choices(self) -> None:
        """Header, cells, the vendor and OS filters."""
        response = self.client.get(LIST_URL)
        html = response.content.decode()
        self.assertIn('<th class="ns-col-vendor">Vendor</th>', html)
        self.assertIn('aria-label="Filter os / model"', html)
        # Under 1280 px the vendor shows under the OS (CSS), the Vendor column is left out.
        self.assertIn('<div class="ns-sub ns-vendor-under">Nokia</div>', html)
        self.assertIn('<span data-tip="From the repository name">SR Linux</span>', html)
        self.assertIn('<span class="ns-muted" data-tip="Not known', html)
        self.assertEqual(response.context["vendor_choices"], ["Juniper", "Nokia", "Unknown"])
        self.assertIn('<option value="Nokia">Nokia</option>', html)

    def test_filters(self) -> None:
        """vendor= and os= keep the matching images; both count as a filter."""
        response = self.client.get(LIST_URL, {"vendor": "Nokia"})
        self.assertEqual([image.pk for image in response.context["images"]], [self.srl.pk])
        response = self.client.get(LIST_URL, {"os": "Unknown"})
        self.assertEqual([image.pk for image in response.context["images"]], [self.widget.pk])
        response = self.client.get(LIST_URL, {"vendor": "Nokia", "os": "cRPD"})
        self.assertEqual(response.context["images"], [])
        self.assertContains(response, "No image matches")


class PlatformViewTests(TestCase):
    """The "Vendor and OS" dialog."""

    def setUp(self) -> None:
        """An image named after nothing known."""
        drop_shipped()
        self.image = make_image("acme/widget", "1")
        self.url = reverse("images:platform", args=[self.image.pk])

    def test_administrators_only(self) -> None:
        """A lab user gets 403."""
        self.client.force_login(make_user("user", Role.LAB_USER))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"vendor": "X"}).status_code, 403)

    def test_dialog_and_save(self) -> None:
        """Dialog with the derived values as placeholders, save, clear."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        dialog = self.client.get(self.url, **HTMX)
        self.assertTemplateUsed(dialog, "image/platform_modal.html")
        self.assertContains(dialog, 'placeholder="Unknown"')
        page = self.client.get(self.url)
        self.assertTemplateUsed(page, "image/platform.html")
        response = self.client.post(self.url, {"vendor": "Acme", "os_model": "WidgetOS"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], LIST_URL + "?tab=library")
        self.image.refresh_from_db()
        self.assertEqual((self.image.vendor, self.image.os_model), ("Acme", "WidgetOS"))
        self.client.post(self.url, {"vendor": "", "os_model": ""})
        self.image.refresh_from_db()
        self.assertEqual((self.image.vendor, self.image.os_model), ("", ""))

    def test_too_long(self) -> None:
        """More than 100 characters: 422 with the error."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        response = self.client.post(self.url, {"vendor": "x" * 101, "os_model": ""}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "invalid-feedback", status_code=422)
