"""Saved configurations of a router whose kind does not extract.

Cisco XRd has no configuration extraction (``NO_EXTRACTION_KINDS``), but it keeps saved
versions like any router: upload, Import, Manage and Git give them, and it boots with them.
Extraction stays refused; apps still have no configuration at all.
"""

import base64
import io
import zipfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.labs.models import Node, NodeConfig
from apps.labs.services.clab import render_clab_yaml, startup_file_paths
from apps.labs.services.configs import ConfigRefused, add_version, configs_zip
from apps.labs.services.studio import palette_templates
from apps.labs.tests.helpers import (
    HTMX,
    make_app_template,
    make_host,
    make_lab,
    make_node,
    make_user,
)
from apps.labs.tests.test_configs import _MediaMixin
from apps.operations.services.labs import LabActionRefused, _deploy_payload, extract_configs

XRD_IMAGE = "ios-xr/xrd-control-plane:24.4.1"


def make_xrd() -> Template:
    """Create a Cisco XRd template, extraction off (as ``clean()`` forces it)."""
    return make_template(
        "Cisco XRd test",
        kind=Template.Kind.CISCO_XRD,
        default_image=XRD_IMAGE,
        vendor="Cisco",
        if_pattern="Gi0-0-0-{n}",
        if_start=0,
        config_extraction=False,
    )


class XrdConfigsTests(_MediaMixin, TestCase):
    """An XRd router keeps versions and boots with them, but is never extracted."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with an XRd router, an SR Linux router and an app."""
        cls.owner = make_user("alice")
        cls.lab = make_lab(cls.owner, make_host())
        cls.xrd = make_xrd()
        cls.pe1 = make_node(cls.lab, cls.xrd, "pe1")
        cls.spine1 = make_node(cls.lab, make_template(), "spine1")
        cls.app1 = make_node(cls.lab, make_app_template(), "app1")

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def url(self, name: str, *args) -> str:
        """Return the URL ``labs:<name>`` of the lab."""
        return reverse(f"labs:{name}", args=[self.lab.pk, *args])

    def save_pe1(self, text: str = "hostname pe1\n") -> NodeConfig:
        """Save ``text`` as the next version of pe1."""
        return add_version(self.pe1, text.encode(), NodeConfig.Origin.UPLOAD, self.owner).config

    def test_keeps_configs_without_extraction(self) -> None:
        """Extraction off, saved configurations on; apps have neither."""
        self.assertFalse(self.xrd.config_extraction)
        self.assertTrue(self.xrd.keeps_configs)
        self.assertFalse(self.app1.template.keeps_configs)
        names = Node.objects.filter(lab=self.lab).with_configs().values_list("name", flat=True)
        self.assertEqual(sorted(names), ["pe1", "spine1"])

    def test_upload(self) -> None:
        """The Upload dialog of the tab makes version 1 of pe1."""
        url = self.url("config-upload", self.pe1.pk)
        self.assertContains(self.client.get(url, **HTMX), "Upload a configuration")
        upload = SimpleUploadedFile("pe1.cfg", b"hostname pe1\n")
        response = self.client.post(url, {"file": upload}, **HTMX)
        self.assertIn("pe1 v1 uploaded", response["HX-Trigger"])
        self.assertEqual(self.pe1.configs.get().origin, NodeConfig.Origin.UPLOAD)

    def test_apps_have_no_configuration(self) -> None:
        """An app still gets no version, and has no upload dialog."""
        with self.assertRaisesMessage(ConfigRefused, "apps have none"):
            add_version(self.app1, b"x\n", NodeConfig.Origin.UPLOAD, self.owner)
        url = self.url("config-upload", self.app1.pk)
        self.assertEqual(self.client.get(url, **HTMX).status_code, 404)

    def test_tab_lists_xrd_without_extract(self) -> None:
        """The tab lists pe1 with its versions and Upload, says why it has no Extract."""
        self.save_pe1()
        tab = self.url("detail") + "?tab=configs"
        content = self.client.get(f"{tab}&node=pe1").content.decode()
        self.assertIn(self.url("config-upload", self.pe1.pk), content)
        self.assertIn("<b>v1</b>", content)
        self.assertIn("Extraction not available for this kind: upload or pull from Git", content)
        self.assertIn("no extraction", content)
        self.assertNotIn("Extract now", content)
        self.assertNotIn("cfg-without", content)
        self.assertNotIn(">app1<", content)
        content = self.client.get(f"{tab}&node=spine1").content.decode()
        self.assertNotIn(
            "Extract now", content, "a draft lab has no Extract button, not a grey one"
        )
        self.assertNotIn("Extraction not available", content)

    def test_start_dialog_and_nodes_tab_show_the_version(self) -> None:
        """The start dialog and the Nodes tab say pe1 boots with its saved version."""
        self.save_pe1()
        dialog = self.client.get(self.url("start"), **HTMX).content.decode()
        self.assertIn("<b>pe1</b></td><td>Saved v1</td>", dialog)
        nodes = self.client.get(self.url("detail") + "?tab=nodes").content.decode()
        self.assertIn("Saved v1", nodes)

    def test_deploy_sends_its_startup_config(self) -> None:
        """The topology points at configs/pe1.cfg and lab.deploy sends the saved text."""
        self.save_pe1("hostname pe1\nusername ${USER}\n")
        paths = startup_file_paths(self.lab)
        self.assertEqual(paths["pe1"], "configs/pe1.cfg")
        self.assertIn("startup-config: configs/pe1.cfg", render_clab_yaml(self.lab, paths))
        payload = _deploy_payload(self.lab)
        files = {item["path"]: base64.b64decode(item["content"]) for item in payload["files"]}
        self.assertEqual(files["configs/pe1.cfg"], b"hostname pe1\nusername $${USER}\n")
        self.assertIn("startup-config: configs/pe1.cfg", payload["yaml"])

    def test_zip_holds_its_version(self) -> None:
        """Download all (zip) holds pe1."""
        self.save_pe1()
        names = zipfile.ZipFile(io.BytesIO(configs_zip(self.lab))).namelist()
        self.assertEqual(names, ["configs/pe1.cfg"])

    def test_extraction_refused(self) -> None:
        """Extract stays refused for pe1 and for an app, with the reason."""
        with self.assertRaisesMessage(LabActionRefused, "Upload a configuration or pull it"):
            extract_configs(self.lab, self.owner, node=self.pe1)
        with self.assertRaisesMessage(LabActionRefused, "apps have none"):
            extract_configs(self.lab, self.owner, node=self.app1)

    def test_studio_offers_the_versions(self) -> None:
        """The studio template of XRd keeps configurations; the app one does not."""
        templates = {item["slug"]: item for item in palette_templates(self.lab)}
        xrd = templates[self.xrd.slug]
        self.assertEqual((xrd["config_extraction"], xrd["keeps_configs"]), (False, True))
        app = templates[self.app1.template.slug]
        self.assertEqual((app["config_extraction"], app["keeps_configs"]), (False, False))
