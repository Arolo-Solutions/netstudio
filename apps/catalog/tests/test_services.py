"""Tests of the catalog services: save with children, listing, usage, enable, delete."""

from unittest import mock

from django.test import TestCase

from apps.catalog.models import Image, Template, TemplateImage, TemplateService, TemplateVolume
from apps.catalog.services import templates
from apps.catalog.tests.helpers import EmptyCatalogTestCase, make_template
from apps.catalog.tests.images.factories import make_image


class SaveTemplateTests(TestCase):
    """``save_template`` replaces the children in one go."""

    def test_replace_children(self) -> None:
        """A second save replaces images, forwards, env; the default image is allowed."""
        template = make_template(
            images=("ghcr.io/nokia/srlinux:24.10.1",), env=({"key": "A", "value": "1"},)
        )
        self.assertEqual(template.images.count(), 2)
        templates.save_template(
            template,
            images=[],
            port_forwards=[{"port": 443, "protocol": "tcp", "description": "HTTPS"}],
            env=[],
            volumes=[],
        )
        self.assertEqual(
            list(template.images.values_list("reference", flat=True)),
            ["ghcr.io/nokia/srlinux:25.7.1"],
        )
        self.assertEqual([str(f) for f in template.port_forwards.all()], ["443/tcp"])
        self.assertFalse(template.env.exists())

    def test_services_replaced_or_kept(self) -> None:
        """``services`` replaces the management services; ``None`` leaves them as they are."""
        template = make_template()
        gnmi = {
            "service": "gnmi",
            "port": 6030,
            "protocol": "tcp",
            "default_on": False,
            "enable": "management api gnmi",
        }
        templates.save_template(
            template, images=[], port_forwards=[], env=[], volumes=[], services=[gnmi]
        )
        self.assertEqual([str(item) for item in template.services.all()], ["gNMI 6030/tcp"])
        templates.save_template(template, images=[], port_forwards=[], env=[], volumes=[])
        self.assertEqual(template.services.get().enable, "management api gnmi")

    def test_volumes_dropped_for_non_apps(self) -> None:
        """Only apps keep volumes, whatever the caller passes."""
        router = make_template(volumes=({"name": "data", "path": "/data"},))
        self.assertFalse(router.volumes.exists())
        app = make_template(
            "Web", "app", "linux", "nginx:1.29-alpine", volumes=({"name": "data", "path": "/d"},)
        )
        self.assertEqual(TemplateVolume.objects.filter(template=app).count(), 1)


class DefaultForwardsTests(TestCase):
    """``default_forwards``: what a new node of a template forwards."""

    def test_services_on_then_free_forwards_once(self) -> None:
        """Services ticked by default first (by port), named by the service; off ones left
        out; a port given by a service and a free forward is kept once."""
        template = make_template(
            port_forwards=(
                {"port": 830, "protocol": "tcp", "description": "dup"},
                {"port": 179, "protocol": "tcp", "description": "BGP"},
            )
        )
        rows = [
            ("ssh", 22, "tcp", True),
            ("netconf", 830, "tcp", True),
            ("snmp", 161, "udp", True),
            ("restconf", 443, "tcp", False),
        ]
        TemplateService.objects.bulk_create(
            TemplateService(template=template, service=s, port=p, protocol=t, default_on=on)
            for s, p, t, on in rows
        )
        self.assertEqual(
            templates.default_forwards(template),
            [
                {"port": 22, "protocol": "tcp", "description": "SSH"},
                {"port": 161, "protocol": "udp", "description": "SNMP"},
                {"port": 830, "protocol": "tcp", "description": "NETCONF"},
                {"port": 179, "protocol": "tcp", "description": "BGP"},
            ],
        )


class ShippedSshServiceTests(TestCase):
    """The shipped templates give SSH as a service, not as a 22/tcp forward."""

    def test_no_shipped_template_keeps_a_22_forward(self) -> None:
        """Every shipped router or firewall has SSH as a service, none as a free forward."""
        from apps.catalog.models import TemplatePortForward

        self.assertFalse(TemplatePortForward.objects.filter(port=22, protocol="tcp").exists())
        routers = Template.objects.exclude(category=Template.Category.APP)
        self.assertTrue(routers.exists())
        for template in routers:
            self.assertIn(
                ("ssh", 22, True),
                list(template.services.values_list("service", "port", "default_on")),
                template.name,
            )


class ListTests(EmptyCatalogTestCase):
    """Filters of the list page and grouping by category."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A router, a disabled firewall and an app."""
        super().setUpTestData()
        cls.srl = make_template()
        cls.fgt = make_template(
            "FortiGate",
            "firewall",
            "fortinet_fortigate",
            "vrnetlab/fortinet_fortigate:7.4.5",
            vendor="Fortinet",
            enabled=False,
        )
        cls.web = make_template("Web server", "app", "linux", "nginx:1.29-alpine", vendor="Generic")

    def test_filters(self) -> None:
        """Search on name, vendor, kind and image; vendor and state filters."""
        self.assertEqual(list(templates.list_templates(search="forti")), [self.fgt])
        self.assertEqual(list(templates.list_templates(search="nginx")), [self.web])
        self.assertEqual(list(templates.list_templates(vendor="Nokia")), [self.srl])
        self.assertEqual(list(templates.list_templates(state="disabled")), [self.fgt])
        self.assertEqual(len(templates.list_templates(state="enabled")), 2)
        self.assertEqual(templates.vendors(), ["Fortinet", "Generic", "Nokia"])

    def test_grouped(self) -> None:
        """Three groups in palette order, each row with its usage."""
        groups = templates.grouped(templates.list_templates())
        self.assertEqual([g["title"] for g in groups], ["Routers", "Firewalls", "Apps"])
        self.assertEqual([r["template"] for r in groups[1]["rows"]], [self.fgt])
        self.assertEqual(groups[0]["rows"][0]["usage"].lab_count, 0)

    def test_grouped_keeps_empty_groups(self) -> None:
        """A filter that keeps only apps still returns the three groups."""
        groups = templates.grouped(templates.list_templates(search="nginx"))
        self.assertEqual([len(g["rows"]) for g in groups], [0, 0, 1])


class EnableDeleteTests(EmptyCatalogTestCase):
    """Enable, disable, delete."""

    def test_enable_disable(self) -> None:
        """``set_enabled`` flips the flag."""
        template = make_template()
        templates.set_enabled(template, False)
        template.refresh_from_db()
        self.assertFalse(template.enabled)
        templates.set_enabled(template, True)
        template.refresh_from_db()
        self.assertTrue(template.enabled)

    def test_delete_unused(self) -> None:
        """An unused template goes with its children; its image stays in the library."""
        make_image("ghcr.io/nokia/srlinux", "25.7.1")
        template = make_template()
        templates.delete_template(template)
        self.assertFalse(Template.objects.exists())
        self.assertFalse(TemplateImage.objects.exists())
        self.assertTrue(Image.objects.filter(reference="ghcr.io/nokia/srlinux:25.7.1").exists())

    def test_delete_used(self) -> None:
        """A template used by a lab is refused: disable it instead."""
        template = make_template()
        used = templates.Usage(labs=["evpn-fabric"], nodes=2)
        with (
            mock.patch.object(templates, "usage", return_value=used),
            self.assertRaises(templates.TemplateInUse),
        ):
            templates.delete_template(template)
        self.assertTrue(Template.objects.filter(pk=template.pk).exists())

    def test_usage_without_labs(self) -> None:
        """Until ``labs.Node`` exists, every template is unused."""
        template = make_template()
        self.assertEqual(templates.usage(template), templates.Usage())
