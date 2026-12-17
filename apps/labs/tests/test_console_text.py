"""Non-ASCII warnings and the ASCII copy of a console-applied configuration."""

import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image
from apps.labs.models import Lab, NodeConfig
from apps.labs.services.clab import import_lab, parse_clab_yaml, readdress
from apps.labs.services.configs import ConfigRefused, add_version
from apps.labs.services.console_text import (
    ascii_text,
    boot_warnings,
    config_warning,
    console_warning,
    first_non_ascii,
    save_ascii_copy,
)
from apps.labs.tests.helpers import HTMX, make_host, make_node, make_user
from apps.labs.tests.test_configs import _LabData, _MediaMixin, make_tar

ORIGIN = NodeConfig.Origin
#: The comment line that hung r5-nx (cisco_n9kv) in the owner's lab.
R5_LINE = "! r5-nx — Cisco NX-OS 10.5(2) (n9kv 9300v)"
R5_CONFIG = f"{R5_LINE}\nhostname r5-nx\n"


class ConsoleTextTests(SimpleTestCase):
    """Detection, warning text and transliteration."""

    def test_first_non_ascii(self) -> None:
        """The first offending line, numbered from 1; None for ASCII text."""
        self.assertIsNone(first_non_ascii("hostname r1\n! ok\n"))
        self.assertEqual(first_non_ascii(f"hostname r5\n{R5_LINE}\n"), (2, R5_LINE))
        long = "x" * 100 + "é" + "y" * 100
        number, line = first_non_ascii(long)
        self.assertEqual(number, 1)
        self.assertIn("é", line)
        self.assertLess(len(line), 70)

    def test_warning_only_for_vm_kinds(self) -> None:
        """N9Kv, C8000V, FortiGate and PAN-OS warn; SR Linux and cEOS read a file."""
        warning = console_warning(Template.Kind.CISCO_N9KV, R5_CONFIG, "r5-nx v1")
        self.assertEqual(
            warning,
            f"r5-nx v1 contains non-ASCII characters (line 1: {R5_LINE}): vrnetlab applies it"
            " over the serial console, which can hang the boot. Replace them (for example —"
            " with -).",
        )
        for kind in (Template.Kind.NOKIA_SRLINUX, Template.Kind.ARISTA_CEOS):
            self.assertEqual(console_warning(kind, R5_CONFIG), "")
        self.assertEqual(console_warning(Template.Kind.CISCO_N9KV, "hostname r5\n"), "")

    def test_no_warning_for_generic_vm(self) -> None:
        """A generic VM boots a VM but reads no startup configuration: nothing typed, no
        warning."""
        self.assertEqual(console_warning(Template.Kind.GENERIC_VM, R5_CONFIG), "")
        self.assertIn("non-ASCII", console_warning(Template.Kind.IPINFUSION_OCNOS, R5_CONFIG))

    def test_no_warning_for_routeros(self) -> None:
        """RouterOS boots a VM too, but gets its file over FTP: no console, no warning."""
        self.assertEqual(console_warning(Template.Kind.MIKROTIK_ROS, R5_CONFIG), "")
        self.assertIn("non-ASCII", console_warning(Template.Kind.FORTINET_FORTIGATE, R5_CONFIG))

    def test_warning_for_ocnos(self) -> None:
        """OcNOS gets its configuration typed on the serial console: it warns, as FortiGate
        does; RouterOS gets its file over FTP and does not."""
        self.assertIn("non-ASCII", console_warning(Template.Kind.IPINFUSION_OCNOS, R5_CONFIG))
        self.assertIn("non-ASCII", console_warning(Template.Kind.FORTINET_FORTIGATE, R5_CONFIG))
        self.assertEqual(console_warning(Template.Kind.MIKROTIK_ROS, R5_CONFIG), "")
        self.assertEqual(console_warning(Template.Kind.IPINFUSION_OCNOS, "hostname oc1\n"), "")

    def test_ascii_text(self) -> None:
        """Dashes, quotes, guillemets and accents are transliterated; the rest becomes _."""
        self.assertEqual(
            ascii_text(R5_CONFIG), "! r5-nx - Cisco NX-OS 10.5(2) (n9kv 9300v)\nhostname r5-nx\n"
        )
        self.assertEqual(
            ascii_text("– ‘a’ “b” « c » é è à ç ü … ñ ß 中"),
            '- \'a\' "b" " c " e e a c u ... n ss _',
        )
        self.assertEqual(ascii_text("plain\n"), "plain\n")


class ConsoleVersionTests(_MediaMixin, _LabData, TestCase):
    """Warnings on the versions of a FortiGate (VM kind), the tab and the ASCII copy."""

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def url(self, name: str, *args) -> str:
        """Return the URL ``labs:<name>`` of the lab."""
        return reverse(f"labs:{name}", args=[self.lab.pk, *args])

    def test_config_warning(self) -> None:
        """A text version of a VM kind warns; a router or a tar version does not."""
        config = add_version(self.fw1, R5_CONFIG.encode(), ORIGIN.UPLOAD).config
        self.assertIn("fw1 v1 contains non-ASCII characters (line 1:", config_warning(config))
        router = add_version(self.spine1, R5_CONFIG.encode(), ORIGIN.UPLOAD).config
        self.assertEqual(config_warning(router), "")
        tar = add_version(self.fw1, make_tar({"a.cfg": R5_CONFIG.encode()}), ORIGIN.UPLOAD)
        self.assertEqual(config_warning(tar.config), "")

    def test_upload_warns(self) -> None:
        """The upload keeps the file as it is and warns in the toast (no silent rewrite)."""
        upload = SimpleUploadedFile("fw1.cfg", R5_CONFIG.encode())
        url = self.url("config-upload", self.fw1.pk)
        response = self.client.post(url, {"file": upload}, **HTMX)
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["status"], "warning")
        self.assertIn("fw1 v1 uploaded. fw1 v1 contains non-ASCII characters", notify["message"])
        self.assertEqual(self.fw1.configs.get().content, R5_CONFIG)

    def test_tab_row_and_ascii_copy(self) -> None:
        """The row warns and offers the copy; the copy is a new version with its comment."""
        config = add_version(self.fw1, R5_CONFIG.encode(), ORIGIN.UPLOAD, self.owner).config
        tab = self.url("detail") + "?tab=configs&node=fw1"
        content = self.client.get(tab).content.decode()
        self.assertIn(f'id="cfg-ascii-{config.pk}"', content)
        self.assertIn(self.url("config-ascii", config.pk), content)
        self.assertIn("Save an ASCII copy", content)
        response = self.client.post(self.url("config-ascii", config.pk), **HTMX)
        self.assertIn("fw1 v2 saved: ASCII copy of v1", response["HX-Trigger"])
        copy = self.fw1.configs.get(version=2)
        self.assertEqual(copy.content, ascii_text(R5_CONFIG))
        self.assertEqual(
            (copy.comment, copy.origin, copy.created_by),
            (
                "ASCII copy of v1",
                ORIGIN.UPLOAD,
                self.owner,
            ),
        )
        self.assertNotIn(f'id="cfg-ascii-{copy.pk}"', self.client.get(tab).content.decode())
        with self.assertRaisesMessage(ConfigRefused, "only ASCII characters already"):
            save_ascii_copy(copy, self.owner)
        response = self.client.post(self.url("config-ascii", copy.pk), **HTMX)
        self.assertEqual(json.loads(response["HX-Trigger"])["notify"]["status"], "error")

    def test_boot_warnings(self) -> None:
        """The start dialog lists what a VM node boots with: the version, else the default."""
        self.assertEqual(boot_warnings(self.lab), [])
        add_version(self.fw1, R5_CONFIG.encode(), ORIGIN.UPLOAD)
        warnings = boot_warnings(self.lab)
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("fw1 v1 contains non-ASCII"))
        add_version(self.fw1, b"hostname fw1\n", ORIGIN.UPLOAD)
        self.assertEqual(boot_warnings(self.lab), [])

    def test_routeros_boots_without_warning(self) -> None:
        """A RouterOS node with non-ASCII is left out of the start dialog; the FortiGate is not."""
        routeros = make_template(
            "MikroTik RouterOS",
            kind=Template.Kind.MIKROTIK_ROS,
            default_image="vrnetlab/mikrotik_routeros:7.16.2",
            if_pattern="eth{n}",
        )
        ros1 = make_node(self.lab, routeros, "ros1")
        ros_config = add_version(ros1, R5_CONFIG.encode(), ORIGIN.UPLOAD).config
        self.assertEqual(config_warning(ros_config), "")
        add_version(self.fw1, R5_CONFIG.encode(), ORIGIN.UPLOAD)
        warnings = boot_warnings(self.lab)
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("fw1 v1 contains non-ASCII"))

    def test_generic_vm_boots_without_warning(self) -> None:
        """A generic VM node with a non-ASCII version is left out of the start dialog."""
        ubuntu = make_template(
            "Our Ubuntu VM",
            kind=Template.Kind.GENERIC_VM,
            default_image="vrnetlab/canonical_ubuntu:jammy",
            if_pattern="eth{n}",
        )
        vm1 = make_node(self.lab, ubuntu, "vm1")
        vm_config = add_version(vm1, R5_CONFIG.encode(), ORIGIN.UPLOAD).config
        self.assertEqual(config_warning(vm_config), "")
        self.assertEqual(boot_warnings(self.lab), [])

    def test_ocnos_boots_with_warning(self) -> None:
        """An OcNOS node with non-ASCII is in the start dialog, next to the FortiGate."""
        ocnos = make_template(
            "IP Infusion OcNOS",
            kind=Template.Kind.IPINFUSION_OCNOS,
            default_image="vrnetlab/ipinfusion_ocnos:7.0.0-262",
            if_pattern="eth{n}",
        )
        oc1 = make_node(self.lab, ocnos, "oc1")
        oc_config = add_version(oc1, R5_CONFIG.encode(), ORIGIN.UPLOAD).config
        self.assertIn("non-ASCII", config_warning(oc_config))
        add_version(self.fw1, R5_CONFIG.encode(), ORIGIN.UPLOAD)
        warnings = boot_warnings(self.lab)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(warnings[0].startswith("fw1 v1 contains non-ASCII"))
        self.assertTrue(warnings[1].startswith("oc1 v1 contains non-ASCII"))


class ImportWarningTests(TestCase):
    """Import and Manage (``import_lab``) warn about a startup-config with non-ASCII."""

    def test_import_warns(self) -> None:
        """The version is kept as it is and the import lists the warning."""
        make_image("vrnetlab/cisco_n9kv", "10.5.2")
        make_template(
            "N9Kv", kind=Template.Kind.CISCO_N9KV, default_image="vrnetlab/cisco_n9kv:10.5.2"
        )
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n"
            "    r5-nx: {kind: cisco_n9kv, image: vrnetlab/cisco_n9kv:10.5.2}\n"
        )
        result.startup_configs["r5-nx"] = R5_CONFIG
        lab = Lab(name="x", host=make_host())
        readdress(result, lab)
        import_lab(result, lab, make_user("alice"), startup_configs=result.startup_configs)
        notice = next(n for n in result.warnings if "non-ASCII" in n.title)
        self.assertTrue(notice.title.startswith("r5-nx v1 has non-ASCII characters (line 1)"))
        self.assertIn("vrnetlab applies it over the serial console", notice.detail)
        self.assertEqual(lab.nodes.get().configs.get().content, R5_CONFIG)
