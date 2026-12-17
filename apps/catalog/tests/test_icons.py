"""Custom template icons: cleaning at upload, the form, the map and the studio."""

import base64
import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.forms import TemplateEditor
from apps.catalog.models import Stack
from apps.catalog.services import icons
from apps.catalog.services.stack_definition import MEMBER_ICONS
from apps.catalog.tests.helpers import EmptyCatalogTestCase, form_data, make_template
from apps.catalog.tests.images.factories import make_image
from apps.catalog.tests.test_forms import post
from apps.labs.services.netmap import device_type
from apps.labs.services.studio import palette_templates, studio_config
from apps.labs.services.topology import lab_payload, parse_payload, save_topology, validate
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user

SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
    b'stroke="currentColor" stroke-width="2">'
    b'<defs><linearGradient id="g"><stop offset="0" stop-color="#3B82F6"/></linearGradient></defs>'
    b'<rect x="2" y="2" width="20" height="20" fill="url(#g)"/></svg>'
)
#: The 8-byte PNG signature and a few bytes: only the signature is looked at.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class BuildIconTests(SimpleTestCase):
    """``icons.build_icon``: an allow-listed 40 x 40 SVG, or an error."""

    def test_svg_cleaned_and_sized(self) -> None:
        """Size forced to 40, viewBox kept, root paint kept on a group, ids prefixed."""
        svg = icons.build_icon(SVG, "srl")
        self.assertTrue(svg.startswith("<svg "))
        self.assertIn('viewBox="0 0 24 24" width="40" height="40"', svg)
        self.assertIn('<g fill="none" stroke="currentColor" stroke-width="2">', svg)
        self.assertIn('id="srl-g"', svg)
        self.assertIn('fill="url(#srl-g)"', svg)

    def test_dangerous_parts_removed(self) -> None:
        """Scripts, handlers, foreignObject, style elements and outside links are dropped."""
        svg = icons.build_icon(
            b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
            b' width="32" height="32" onload="alert(1)">'
            b"<script>alert(1)</script><style>rect{fill:red}</style>"
            b'<foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject>'
            b'<a href="javascript:alert(1)"><rect width="4" height="4"/></a>'
            b'<image xlink:href="https://evil.example/x.png" width="4" height="4"/>'
            b'<rect width="8" height="8" onclick="alert(1)" fill="url(https://evil.example/#x)"'
            b' style="fill:red;background:url(https://evil.example/y)"/></svg>',
            "t",
        )
        for bad in ("script", "alert", "onload", "onclick", "foreignObject", "<style", "evil"):
            self.assertNotIn(bad, svg)
        self.assertIn('viewBox="0 0 32 32"', svg)
        self.assertIn('<rect width="8" height="8" style="fill:red">', svg)
        self.assertIn('<image width="4" height="4">', svg)

    def test_doctype_refused(self) -> None:
        """No DTD: entity expansion and external entities are refused before parsing."""
        with self.assertRaisesMessage(icons.IconError, "DOCTYPE"):
            icons.build_icon(
                b'<!DOCTYPE svg [<!ENTITY a "aaa">]><svg xmlns="http://www.w3.org/2000/svg">'
                b"<text>&a;</text></svg>",
                "t",
            )

    def test_raster_wrapped(self) -> None:
        """A PNG is drawn by an SVG ``<image>`` holding it as a data URI."""
        svg = icons.build_icon(PNG, "t")
        self.assertIn('width="40" height="40"', svg)
        self.assertIn('href="data:image/png;base64,' + base64.b64encode(PNG).decode(), svg)

    def test_refused_files(self) -> None:
        """Empty, too large, not an image, not an SVG root, nothing drawn."""
        cases = {
            b"": "empty",
            b"<" * (icons.MAX_ICON_FILE + 1): "larger than 256 KB",
            b"%PDF-1.7": "Upload an SVG",
            b"<html><body/></html>": "Upload an SVG",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>x</script></svg>': "draws nothing",
        }
        for data, message in cases.items():
            with self.subTest(message=message), self.assertRaisesMessage(icons.IconError, message):
                icons.build_icon(data, "t")


class IconFormTests(EmptyCatalogTestCase):
    """Upload, keep, replace and remove the icon from the template form."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The image of the form data, no shipped template."""
        super().setUpTestData()
        make_image("ghcr.io/nokia/srlinux", "25.7.1")

    def editor(self, files=None, instance=None, **overrides) -> TemplateEditor:
        """A bound editor on the valid form data."""
        if instance is not None:
            overrides.setdefault("name", instance.name)
        return TemplateEditor(post(form_data(**overrides)), files or {}, instance=instance)

    def test_upload_keep_remove(self) -> None:
        """Stored cleaned and prefixed with the slug; kept with no file; removed on request."""
        editor = self.editor(files={"icon_file": SimpleUploadedFile("srl.svg", SVG)})
        self.assertTrue(editor.is_valid(), editor.form.errors)
        template = editor.save()
        self.assertIn('id="nokia-sr-linux-g"', template.icon_svg)
        self.assertEqual(template.map_icon, "tpl-nokia-sr-linux")
        kept = self.editor(instance=template)
        self.assertTrue(kept.is_valid(), kept.form.errors)
        self.assertTrue(kept.save().icon_svg)
        removed = self.editor(instance=template, icon_remove="on")
        self.assertTrue(removed.is_valid())
        template = removed.save()
        self.assertEqual((template.icon_svg, template.map_icon), ("", "router"))

    def test_bad_file_on_the_field(self) -> None:
        """A file that is not an icon is an error on ``icon_file``."""
        editor = self.editor(files={"icon_file": SimpleUploadedFile("x.pdf", b"%PDF-1.7")})
        self.assertFalse(editor.is_valid())
        self.assertIn("Upload an SVG", editor.form.errors["icon_file"][0])


class IconPageTests(TestCase):
    """The template page shows the icon; the map and the studio draw and register it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A template with a custom icon, used by a node of a lab."""
        cls.template = make_template(icon_svg=icons.build_icon(SVG, "nokia-sr-linux"))
        cls.owner = make_user("alice")
        cls.lab = make_lab(cls.owner, make_host())
        cls.node = make_node(cls.lab, cls.template)

    def test_template_page(self) -> None:
        """Current icon as an image, the remove switch, the palette preview."""
        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        response = self.client.get(reverse("templates:detail", args=[self.template.pk]))
        self.assertContains(response, self.template.icon_url, count=2)
        self.assertContains(response, 'name="icon_remove"')

    def test_map_and_studio(self) -> None:
        """Nodes are drawn with ``tpl-<slug>``; both pages register the SVG in NetMap."""
        self.assertEqual(device_type(self.node), "tpl-nokia-sr-linux")
        data = {t["slug"]: t for t in palette_templates(self.lab)}["nokia-sr-linux"]
        self.assertEqual(data["netmap_type"], "tpl-nokia-sr-linux")
        self.assertEqual(data["icon_url"], self.template.icon_url)
        self.client.force_login(self.owner)
        for name in ("labs:detail", "labs:studio"):
            with self.subTest(page=name):
                response = self.client.get(reverse(name, args=[self.lab.pk]))
                self.assertContains(response, "js/template-icons.js")
                registered = json.loads(_json(response, "template-icons"))
                self.assertEqual(registered["tpl-nokia-sr-linux"], self.template.icon_svg)
                self.assertNotContains(response, "js/stack-icons.js")
                self.assertTrue(registered["stack-prelude"].startswith("<svg "))

    def test_node_icon(self) -> None:
        """A node takes a built-in or custom icon in the studio; empty is the template icon."""
        choices = studio_config(self.lab, True, self.owner)["icons"]
        self.assertIn(("switch", "switch"), choices)
        self.assertIn(("tpl-nokia-sr-linux", "Nokia SR Linux"), choices)
        payload = lab_payload(self.lab)
        self.assertEqual(payload["nodes"][0]["icon"], "")
        payload["nodes"][0]["icon"] = "nope"
        issues = validate(self.lab, parse_payload(payload)).errors
        self.assertEqual([(i.field, i.code) for i in issues], [("icon", "unknown_icon")])
        payload["nodes"][0]["icon"] = "switch"
        save_topology(self.lab, parse_payload(payload), self.owner, None)
        self.node.refresh_from_db()
        self.assertEqual((self.node.icon, device_type(self.node)), ("switch", "switch"))


class BuiltinIconTests(TestCase):
    """The stack icons are SVG files of ``static/img/netmap`` sent by ``{% template_icons %}``."""

    def test_tag_sends_every_stack_icon(self) -> None:
        """Each stack logo and member icon a lab can draw is in the JSON script, as an SVG."""
        html = Template("{% load catalog_ui %}{% template_icons %}").render(Context())
        registered = json.loads(html[html.index(">") + 1 : html.rindex("</script>")])
        names = {Stack(logo=logo).map_icon for logo in Stack.Logo.values}
        names |= {n for n in MEMBER_ICONS.values() if n.startswith("stack-")}
        self.assertEqual(set(registered), names)
        for name, svg in registered.items():
            with self.subTest(icon=name):
                self.assertTrue(svg.startswith("<svg ") and svg.endswith("</svg>"))
                self.assertIn('width="40" height="40"', svg)
                self.assertNotIn("<script", svg)

    def test_template_icon_next_to_the_builtin_ones(self) -> None:
        """A template with a custom icon adds ``tpl-<slug>``; the built-in icons stay."""
        template = make_template(icon_svg=icons.build_icon(SVG, "nokia-sr-linux"))
        html = Template("{% load catalog_ui %}{% template_icons %}").render(Context())
        registered = json.loads(html[html.index(">") + 1 : html.rindex("</script>")])
        self.assertEqual(registered["tpl-nokia-sr-linux"], template.icon_svg)
        self.assertIn("stack-database", registered)


def _json(response, element_id: str) -> str:
    """Text of the JSON script ``element_id`` of a page."""
    html = response.content.decode()
    start = html.index(f'<script id="{element_id}" type="application/json">')
    start = html.index(">", start) + 1
    return html[start : html.index("</script>", start)]
