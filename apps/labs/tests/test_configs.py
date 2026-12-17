"""Saved node configurations: services, retention and the tab."""

import io
import json
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.labs.models import Lab, LabShare, Node, NodeConfig
from apps.labs.services.configs import (
    ConfigRefused,
    add_version,
    config_text,
    configs_zip,
    delete_version,
    diff_lines,
    escape_startup_text,
    export_zip,
    parse_config,
    prune_versions,
    reset_startup,
    set_pinned,
    set_startup,
    startup_bytes,
    startup_passes,
)
from apps.labs.tasks import prune_node_configs
from apps.labs.templatetags.configs import diff_markup
from apps.labs.tests.helpers import (
    HTMX,
    make_app_template,
    make_host,
    make_lab,
    make_node,
    make_user,
)
from apps.labs.views.common import TABS

ORIGIN = NodeConfig.Origin


def make_tar(files: dict[str, bytes]) -> bytes:
    """Return a tar archive holding ``files`` (path to bytes)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path, data in files.items():
            info = tarfile.TarInfo(path)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def make_bomb() -> bytes:
    """Return a small tar.gz holding 11 MB of zeros once decompressed (over the 10 MB limit)."""
    buffer = io.BytesIO()
    size = 11 * 1024 * 1024
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("zeros.cfg")
        info.size = size
        archive.addfile(info, io.BytesIO(bytes(size)))
    return buffer.getvalue()


class _MediaMixin:
    """Store version files in a temporary NODE_CONFIG_ROOT, removed after the class.

    MEDIA_ROOT gets a folder of its own too: a file found there is a file the front server
    would serve to anyone.
    """

    @classmethod
    def setUpClass(cls) -> None:
        """Point NODE_CONFIG_ROOT and MEDIA_ROOT at temporary folders."""
        cls._media = tempfile.mkdtemp()
        cls._config_root = tempfile.mkdtemp()
        cls._media_override = override_settings(
            MEDIA_ROOT=cls._media, NODE_CONFIG_ROOT=cls._config_root
        )
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove the temporary folders."""
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media, ignore_errors=True)
        shutil.rmtree(cls._config_root, ignore_errors=True)


class _LabData:
    """A lab with two routers, a firewall and an app."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Create the owner, the lab and its nodes."""
        cls.owner = make_user("alice")
        cls.lab = make_lab(cls.owner, make_host())
        router = make_template()
        firewall = make_template(
            "FortiGate",
            category=Template.Category.FIREWALL,
            kind=Template.Kind.FORTINET_FORTIGATE,
            default_image="fortigate:7.4",
            netmap_type=Template.NetmapType.FIREWALL,
        )
        cls.spine1 = make_node(cls.lab, router, "spine1")
        cls.spine2 = make_node(cls.lab, router, "spine2")
        cls.fw1 = make_node(cls.lab, firewall, "fw1")
        cls.app1 = make_node(cls.lab, make_app_template(), "app1")


class ParseConfigTests(SimpleTestCase):
    """What an uploaded file can be."""

    def test_text(self) -> None:
        """UTF-8 text is a text configuration."""
        self.assertEqual(parse_config(b"hostname spine1\n"), ("hostname spine1\n", None))

    def test_tar(self) -> None:
        """A tar archive is kept as a file."""
        data = make_tar({"a.cfg": b"one"})
        self.assertEqual(parse_config(data), ("", data))

    def test_decompression_bomb_refused(self) -> None:
        """A small tar.gz that expands past 10 MB is refused at upload."""
        data = make_bomb()
        self.assertLess(len(data), 100 * 1024)
        with self.assertRaisesMessage(ConfigRefused, "more than 10 MB once decompressed"):
            parse_config(data)

    def test_refused(self) -> None:
        """Empty files and binaries that are not a tar are refused."""
        for data in (b"", b"\x00\x01\x02binary", b"\xff\xfe\xfa"):
            with self.subTest(data=data), self.assertRaises(ConfigRefused):
                parse_config(data)


class DiffMarkupTests(SimpleTestCase):
    """The template filter that draws a diff."""

    def test_classes(self) -> None:
        """Hunks, additions and removals get their class; file headers are left out."""
        html = diff_markup(["--- v1", "+++ v2", "@@ -1 +1 @@", "-old <b>", "+new", " same"])
        self.assertNotIn("v1", html)
        self.assertIn('<div class="hunk">@@ -1 +1 @@</div>', html)
        self.assertIn('<div class="del">-old &lt;b&gt;</div>', html)
        self.assertIn('<div class="add">+new</div>', html)
        self.assertIn('<div class=""> same</div>', html)

    def test_same(self) -> None:
        """No difference says so."""
        self.assertIn("Same content.", diff_markup([]))


class VersionServiceTests(_MediaMixin, _LabData, TestCase):
    """Versions, startup choice, delete, zip."""

    def test_numbering_and_dedup(self) -> None:
        """Versions count from 1 per node; the same content as the latest adds nothing."""
        first = add_version(self.spine1, b"a\n", ORIGIN.UPLOAD, self.owner, " BGP OK ")
        second = add_version(self.spine1, b"b\n", ORIGIN.UPLOAD)
        same = add_version(self.spine1, b"b\n", ORIGIN.UPLOAD)
        other = add_version(self.spine2, b"a\n", ORIGIN.UPLOAD)
        self.assertEqual((first.config.version, second.config.version), (1, 2))
        self.assertTrue(first.created and second.created and other.created)
        self.assertFalse(same.created)
        self.assertEqual(same.config.pk, second.config.pk)
        self.assertEqual(other.config.version, 1)
        self.assertEqual(first.config.comment, "BGP OK")
        self.assertEqual(first.config.created_by, self.owner)
        self.assertEqual(len(first.config.sha256), 64)
        # Back to an older content is a change.
        self.assertTrue(add_version(self.spine1, b"a\n", ORIGIN.UPLOAD).created)

    def test_app_refused(self) -> None:
        """Apps have no configuration."""
        with self.assertRaises(ConfigRefused):
            add_version(self.app1, b"x", ORIGIN.UPLOAD)

    def test_tar_version(self) -> None:
        """A tar is stored as a file, shown file by file, extracted in the zip."""
        data = make_tar({"b.conf": b"set b\n", "a.conf": b"set a\n", "../evil": b"x"})
        config = add_version(self.fw1, data, ORIGIN.UPLOAD).config
        self.assertTrue(config.file)
        self.assertEqual(config.content, "")
        self.assertEqual(config_text(config), "### a.conf\nset a\n### b.conf\nset b\n")
        add_version(self.spine1, b"hostname spine1\n", ORIGIN.UPLOAD)
        names = zipfile.ZipFile(io.BytesIO(configs_zip(self.lab))).namelist()
        self.assertEqual(
            sorted(names), ["configs/fw1/a.conf", "configs/fw1/b.conf", "configs/spine1.cfg"]
        )
        name, storage = config.file.name, config.file.storage
        with self.captureOnCommitCallbacks(execute=True):
            delete_version(config)
        self.assertFalse(storage.exists(name))

    def test_tar_stored_out_of_media(self) -> None:
        """A tar goes to the private NODE_CONFIG_ROOT, never under MEDIA_ROOT, and has no URL."""
        config = add_version(self.fw1, make_tar({"a.conf": b"set a\n"}), ORIGIN.UPLOAD).config
        path = Path(config.file.path).resolve()
        self.assertTrue(path.is_relative_to(Path(self._config_root).resolve()))
        self.assertTrue(path.is_file())
        self.assertEqual([p for p in Path(self._media).rglob("*") if p.is_file()], [])
        with self.assertRaises(ValueError):
            config.file.url  # noqa: B018 (the property raises)

    def test_stored_bomb_not_expanded(self) -> None:
        """A bomb stored before the upload check is not expanded: the view says so, the zip
        holds the archive as it is."""
        data = make_bomb()
        config = NodeConfig(node=self.fw1, version=1, sha256="0" * 64, origin=ORIGIN.UPLOAD)
        config.file.save("bomb.tar", ContentFile(data), save=False)
        config.save()
        self.assertIn("[not shown: The archive holds more than 10 MB", config_text(config))
        archive = zipfile.ZipFile(io.BytesIO(configs_zip(self.lab)))
        self.assertEqual(archive.namelist(), ["configs/fw1.tar"])
        self.assertEqual(archive.read("configs/fw1.tar"), data)

    def test_zip_latest_only(self) -> None:
        """The zip holds the latest version of each node."""
        add_version(self.spine1, b"old\n", ORIGIN.UPLOAD)
        add_version(self.spine1, b"new\n", ORIGIN.UPLOAD)
        archive = zipfile.ZipFile(io.BytesIO(configs_zip(self.lab)))
        self.assertEqual(archive.namelist(), ["configs/spine1.cfg"])
        self.assertEqual(archive.read("configs/spine1.cfg"), b"new\n")

    def test_diff(self) -> None:
        """The diff goes from the old version to the new one."""
        old = add_version(self.spine1, b"a\nb\n", ORIGIN.UPLOAD).config
        new = add_version(self.spine1, b"a\nc\n", ORIGIN.UPLOAD).config
        lines = diff_lines(old, new)
        self.assertEqual(lines[:2], ["--- v1", "+++ v2"])
        self.assertIn("-b", lines)
        self.assertIn("+c", lines)

    def test_startup_choice(self) -> None:
        """A chosen version, latest or template; each change bumps the topology version."""
        config = add_version(self.spine1, b"a\n", ORIGIN.UPLOAD).config
        before = Lab.objects.get(pk=self.lab.pk).topology_version
        set_startup(self.spine1, Node.StartupChoice.VERSION, config)
        self.spine1.refresh_from_db()
        self.assertEqual(self.spine1.startup_version, config)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, before + 1)
        set_startup(self.spine1, Node.StartupChoice.TEMPLATE, config)
        self.spine1.refresh_from_db()
        self.assertEqual(self.spine1.startup_choice, Node.StartupChoice.TEMPLATE)
        self.assertIsNone(self.spine1.startup_version)
        other = add_version(self.spine2, b"z\n", ORIGIN.UPLOAD).config
        with self.assertRaises(ConfigRefused):
            set_startup(self.spine1, Node.StartupChoice.VERSION, other)
        with self.assertRaises(ConfigRefused):
            set_startup(self.spine1, Node.StartupChoice.VERSION, None)

    def test_delete_chosen_version(self) -> None:
        """Deleting the version a node boots with puts it back on the latest one."""
        first = add_version(self.spine1, b"a\n", ORIGIN.UPLOAD).config
        add_version(self.spine1, b"b\n", ORIGIN.UPLOAD)
        set_startup(self.spine1, Node.StartupChoice.VERSION, first)
        self.assertTrue(delete_version(first))
        self.spine1.refresh_from_db()
        self.assertEqual(self.spine1.startup_choice, Node.StartupChoice.LATEST)
        latest = self.spine1.configs.get()
        self.assertFalse(delete_version(latest))

    def test_reset(self) -> None:
        """Reset all puts every node on its template default; versions are kept."""
        config = add_version(self.spine1, b"a\n", ORIGIN.UPLOAD).config
        set_startup(self.spine1, Node.StartupChoice.VERSION, config)
        self.assertEqual(reset_startup(self.lab), 4)
        choices = set(self.lab.nodes.values_list("startup_choice", "startup_version"))
        self.assertEqual(choices, {(Node.StartupChoice.TEMPLATE, None)})
        self.assertTrue(NodeConfig.objects.filter(pk=config.pk).exists())

    def test_export_escaped(self) -> None:
        """The exported startup file is escaped like the one a start writes."""
        add_version(self.spine1, b"description ${HOME} {{x}}\n", ORIGIN.UPLOAD)
        with zipfile.ZipFile(io.BytesIO(export_zip(self.lab))) as archive:
            content = archive.read("configs/spine1.cfg")
        self.assertEqual(content, b'description $${HOME} {{"{{"}}x}}\n')

    def test_startup_bytes(self) -> None:
        """A SR Linux JSON version is escaped twice, a firewall one once."""
        srl = add_version(self.spine1, b'{"d": "${HOME}"}', ORIGIN.UPLOAD).config
        fw = add_version(self.fw1, b'{"d": "${HOME}"}', ORIGIN.UPLOAD).config
        self.assertEqual(startup_bytes(srl), b'{"d": "$$$${HOME}"}')
        self.assertEqual(startup_bytes(fw), b'{"d": "$${HOME}"}')

    def test_export(self) -> None:
        """Export: the topology file and the startup file of each node that has one."""
        add_version(self.spine1, b"hostname spine1\n", ORIGIN.UPLOAD)
        old = add_version(self.spine2, b"old\n", ORIGIN.UPLOAD).config
        add_version(self.spine2, b"new\n", ORIGIN.UPLOAD)
        set_startup(self.spine2, Node.StartupChoice.VERSION, old)
        with zipfile.ZipFile(io.BytesIO(export_zip(self.lab))) as archive:
            names = sorted(archive.namelist())
            self.assertEqual(
                names, ["configs/spine1.cfg", "configs/spine2.cfg", f"{self.lab.name}.clab.yml"]
            )
            self.assertEqual(archive.read("configs/spine1.cfg"), b"hostname spine1\n")
            self.assertEqual(archive.read("configs/spine2.cfg"), b"old\n")
            yaml_text = archive.read(f"{self.lab.name}.clab.yml").decode()
        self.assertIn("startup-config: configs/spine1.cfg", yaml_text)
        self.assertNotIn("configs/fw1.cfg", yaml_text)


class EscapeStartupTests(SimpleTestCase):
    """``escape_startup_text``: containerlab gives back the saved text.

    The same cases are run through containerlab's own ``SubstituteEnvsAndTemplate`` by the
    daemon test ``TestStartupEscapeRoundTrip`` (``daemon/internal/jobs``).
    """

    CASES = {
        "plain": ("hostname spine1\ninterface e1-1\n", "hostname spine1\ninterface e1-1\n"),
        "env": ("description ${HOME}", "description $${HOME}"),
        "bare variable": ("$HOME and $1", "$$HOME and $$1"),
        "double dollar": ("cost $$", "cost $$$$"),
        "lone dollar": ("ends with $", "ends with $$"),
        "action": ("{{ .X }}", '{{"{{"}} .X }}'),
        "four braces": ("{{{{", '{{"{{"}}{{"{{"}}'),
        "three braces": ("{{{ }}}", '{{"{{"}}{ }}}'),
        "closing only": ("a }} b", "a }} b"),
        "both": ('x ${A:-b} {{x}} "q"', 'x $${A:-b} {{"{{"}}x}} "q"'),
    }

    def test_cases(self) -> None:
        """Each case gives the expected escaped text."""
        for name, (text, escaped) in self.CASES.items():
            with self.subTest(name):
                self.assertEqual(escape_startup_text(text), escaped)

    def test_twice(self) -> None:
        """Two passes escape the escaped text again (SR Linux JSON, ``TWICE_FOR_JSON_KINDS``)."""
        text = '{"description": "o4 ${HOME} {{x}}"}'
        self.assertEqual(
            escape_startup_text(text, 2),
            '{"description": "o4 $$$${HOME} {{"{{"}}"{{"{{"}}"}}x}}"}',
        )
        self.assertEqual(
            escape_startup_text(text, 2), escape_startup_text(escape_startup_text(text))
        )

    def test_passes(self) -> None:
        """SR Linux substitutes a JSON file twice, a CLI file once; other kinds once."""
        self.assertEqual(startup_passes("nokia_srlinux", ' \n {"a": 1}'), 2)
        self.assertEqual(startup_passes("nokia_srlinux", "set / system name host-name a"), 1)
        self.assertEqual(startup_passes("arista_ceos", '{"a": 1}'), 1)
        self.assertEqual(startup_passes("fortinet_fortigate", "config system global"), 1)

    def test_plain_text_unchanged(self) -> None:
        """Text without ``$`` nor ``{{`` is sent as it is."""
        text = '{"srl_nokia-system:system": {"name": {"host-name": "srl1"}}}\n'
        self.assertEqual(escape_startup_text(text), text)


class RetentionTests(_MediaMixin, _LabData, TestCase):
    """Nightly retention: unpinned versions beyond the last 20 per node."""

    def add(self, node: Node, count: int) -> list[NodeConfig]:
        """Add ``count`` versions to ``node``."""
        return [add_version(node, f"v{n}\n".encode(), ORIGIN.STOP).config for n in range(count)]

    def test_prune(self) -> None:
        """The 20 newest stay; older ones go unless pinned or chosen to boot."""
        configs = self.add(self.spine1, 25)
        self.add(self.spine2, 20)
        set_pinned(configs[0], True)
        set_startup(self.spine1, Node.StartupChoice.VERSION, configs[1])
        self.assertEqual(prune_node_configs(), 3)
        kept = list(self.spine1.configs.order_by("version").values_list("version", flat=True))
        self.assertEqual(kept, [1, 2, *range(6, 26)])
        self.assertEqual(self.spine2.configs.count(), 20)
        self.assertEqual(prune_versions(), 0)


class ConfigsTabTests(_MediaMixin, _LabData, TestCase):
    """The Configurations tab and its actions, with read and write access."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Add a reader, a stranger and two versions of spine1."""
        super().setUpTestData()
        cls.reader = make_user("thomas", Role.VIEWER)
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        cls.stranger = make_user("eve")
        cls.v1 = add_version(cls.spine1, b"router bgp 65001\n", ORIGIN.STOP, cls.owner).config
        cls.v2 = add_version(
            cls.spine1, b"router bgp 65002\n", ORIGIN.MANUAL, cls.owner, "BGP OK"
        ).config

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def url(self, name: str, *args) -> str:
        """Return the URL ``labs:<name>`` of the lab."""
        return reverse(f"labs:{name}", args=[self.lab.pk, *args])

    def tab_url(self, node: str = "") -> str:
        """Return the URL of the tab."""
        url = self.url("detail") + "?tab=configs"
        return f"{url}&node={node}" if node else url

    def test_tab_full_page(self) -> None:
        """The tab lists routers and firewalls, not apps, with the versions of the first."""
        response = self.client.get(self.tab_url())
        self.assertContains(response, "Configurations")
        content = response.content.decode()
        self.assertIn("fw1", content)
        self.assertNotIn(">app1<", content)
        # fw1 is first by name: no version yet.
        self.assertIn("No saved version yet", content)
        # What versions, extraction and Git are, on top of the tab.
        self.assertIn('id="cfg-intro"', content)
        self.assertIn("No repository linked", content)

    def test_router_without_extraction_is_listed(self) -> None:
        """A router whose template does not extract keeps versions."""
        linux = make_template(
            "Linux router",
            kind=Template.Kind.LINUX,
            default_image="alpine:3",
            config_extraction=False,
        )
        r1 = make_node(self.lab, linux, "r1")
        add_version(r1, b"x\n", ORIGIN.UPLOAD, self.owner)
        content = self.client.get(self.tab_url("r1")).content.decode()
        self.assertNotIn('id="cfg-without"', content)
        self.assertIn('id="cfg-no-extraction"', content)
        self.assertIn(self.url("config-upload", r1.pk), content)

    def test_tab_node(self) -> None:
        """``?node=`` shows that node, its versions, the boot choice and the diff."""
        response = self.client.get(self.tab_url("spine1"), **HTMX, HTTP_HX_TARGET="tab-content")
        self.assertTemplateUsed(response, "lab/partials/tab_configs.html")
        self.assertContains(response, "<b>v2</b>", html=False)
        self.assertContains(response, "Latest saved version (v2)")
        self.assertContains(response, "BGP OK")
        self.assertContains(response, '<div class="del">-router bgp 65001</div>', html=True)
        self.assertContains(response, self.url("config-pin", self.v1.pk))
        self.assertContains(response, self.url("config-upload", self.spine1.pk))

    def test_tab_says_origin_and_boot_version(self) -> None:
        """The origin in words, the version the node boots with marked."""
        content = self.client.get(self.tab_url("spine1")).content.decode()
        self.assertIn("<td>Extracted on demand</td>", content)
        self.assertIn("<td>Extracted at stop</td>", content)
        self.assertEqual(content.count(">boots next</span>"), 1)
        self.assertRegex(content, r"<b>v2</b>[^\n]*boots next")
        self.spine1.startup_choice = "version"
        self.spine1.startup_version = self.v1
        self.spine1.save()
        content = self.client.get(self.tab_url("spine1")).content.decode()
        self.assertRegex(content, r"<b>v1</b>[^\n]*boots next")
        self.assertNotRegex(content, r"<b>v2</b>[^\n]*boots next")
        self.assertIn("2 saved versions · boots with v1", content)

    def test_reader_sees_no_write_action(self) -> None:
        """A viewer reads the versions but gets no pin, upload, delete or reset."""
        self.client.force_login(self.reader)
        response = self.client.get(self.tab_url("spine1"))
        self.assertContains(response, "<b>v2</b>", html=False)
        self.assertNotContains(response, self.url("config-pin", self.v1.pk))
        self.assertNotContains(response, self.url("config-upload", self.spine1.pk))
        self.assertNotContains(response, self.url("configs-reset"))
        self.assertContains(response, self.url("config-download", self.v1.pk))
        for name, args in (
            ("config-pin", [self.v1.pk]),
            ("config-delete", [self.v1.pk]),
            ("config-startup", [self.spine1.pk]),
            ("configs-reset", []),
            ("config-upload", [self.spine1.pk]),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.client.post(self.url(name, *args), **HTMX).status_code, 403)

    def test_stranger_gets_404(self) -> None:
        """No access: the lab does not exist."""
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(self.url("config-download", self.v1.pk)).status_code, 404)

    def test_other_lab_version_404(self) -> None:
        """A version of another lab is not found through this lab."""
        other = make_lab(self.owner, self.lab.host, "other")
        node = make_node(other, self.spine1.template, "r1")
        config = add_version(node, b"x\n", ORIGIN.UPLOAD).config
        self.assertEqual(self.client.get(self.url("config-download", config.pk)).status_code, 404)

    def test_pin(self) -> None:
        """Pin through HTMX: the tab comes back in place with a toast."""
        response = self.client.post(self.url("config-pin", self.v1.pk), **HTMX)
        self.assertEqual(response["HX-Retarget"], "#tab-content")
        self.assertIn("spine1 v1 pinned", response["HX-Trigger"])
        self.assertIn("close-modal", response["HX-Trigger-After-Settle"])
        self.assertContains(response, "Pinned: never deleted by cleanup")
        self.v1.refresh_from_db()
        self.assertTrue(self.v1.pinned)
        response = self.client.post(self.url("config-pin", self.v1.pk))
        self.assertRedirects(response, self.tab_url("spine1"), fetch_redirect_response=False)
        self.v1.refresh_from_db()
        self.assertFalse(self.v1.pinned)

    def test_view_and_download(self) -> None:
        """View in a dialog, download as ``<node>-v<n>.cfg``."""
        response = self.client.get(self.url("config", self.v1.pk), **HTMX)
        self.assertContains(response, "router bgp 65001")
        self.assertRedirects(
            self.client.get(self.url("config", self.v1.pk)),
            self.tab_url("spine1"),
            fetch_redirect_response=False,
        )
        response = self.client.get(self.url("config-download", self.v1.pk))
        self.assertEqual(response.content, b"router bgp 65001\n")
        self.assertIn('filename="spine1-v1.cfg"', response["Content-Disposition"])

    def test_zip(self) -> None:
        """Download all (zip)."""
        response = self.client.get(self.url("configs-zip"))
        self.assertIn('filename="dc-fabric-configs.zip"', response["Content-Disposition"])
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        self.assertEqual(archive.read("configs/spine1.cfg"), b"router bgp 65002\n")

    def test_diff(self) -> None:
        """The Compare panel for two chosen versions."""
        url = self.url("config-diff", self.spine1.pk)
        response = self.client.get(f"{url}?old={self.v2.pk}&new={self.v1.pk}", **HTMX)
        self.assertContains(response, '<div class="add">+router bgp 65001</div>', html=True)
        response = self.client.get(f"{url}?old={self.v1.pk}&new={self.v1.pk}", **HTMX)
        self.assertContains(response, "Same content.")

    def test_upload(self) -> None:
        """A file becomes the next version; the same content again adds nothing."""
        url = self.url("config-upload", self.spine1.pk)
        self.assertContains(self.client.get(url, **HTMX), "Upload a configuration")
        upload = SimpleUploadedFile("spine1.cfg", b"router bgp 65003\n")
        response = self.client.post(url, {"file": upload, "comment": "by hand"}, **HTMX)
        self.assertIn("spine1 v3 uploaded", response["HX-Trigger"])
        config = self.spine1.configs.get(version=3)
        self.assertEqual((config.origin, config.comment), (ORIGIN.UPLOAD, "by hand"))
        self.assertEqual(config.created_by, self.owner)
        upload = SimpleUploadedFile("spine1.cfg", b"router bgp 65003\n")
        response = self.client.post(url, {"file": upload}, **HTMX)
        self.assertIn("Same as spine1 v3: no new version", response["HX-Trigger"])

    def test_upload_refused(self) -> None:
        """No file, or a binary that is not a tar: the dialog comes back with 422."""
        url = self.url("config-upload", self.spine1.pk)
        response = self.client.post(url, {}, **HTMX)
        self.assertContains(response, "Choose a configuration file.", status_code=422)
        upload = SimpleUploadedFile("x.bin", b"\x00\x01binary")
        response = self.client.post(url, {"file": upload}, **HTMX)
        self.assertContains(response, "Not a text configuration", status_code=422)
        self.assertEqual(self.spine1.configs.count(), 2)
        self.assertEqual(
            self.client.get(self.url("config-upload", self.app1.pk), **HTMX).status_code, 404
        )

    def test_startup(self) -> None:
        """The boot select: a version, latest, template; an unknown value is refused."""
        url = self.url("config-startup", self.spine1.pk)
        response = self.client.post(url, {"startup": str(self.v1.pk)}, **HTMX)
        self.assertIn("spine1 boots with v1 at the next start", response["HX-Trigger"])
        self.spine1.refresh_from_db()
        self.assertEqual(self.spine1.startup_version, self.v1)
        self.client.post(url, {"startup": "template"}, **HTMX)
        self.spine1.refresh_from_db()
        self.assertEqual(self.spine1.startup_choice, Node.StartupChoice.TEMPLATE)
        other = add_version(self.spine2, b"x\n", ORIGIN.UPLOAD).config
        response = self.client.post(url, {"startup": str(other.pk)}, **HTMX)
        trigger = json.loads(response["HX-Trigger"])
        self.assertEqual(trigger["notify"]["status"], "error")
        self.spine1.refresh_from_db()
        self.assertEqual(self.spine1.startup_choice, Node.StartupChoice.TEMPLATE)
        for value in ("99999999999999999999", "x"):
            with self.subTest(value=value):
                response = self.client.post(url, {"startup": value}, **HTMX)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Pick a saved version of spine1", response["HX-Trigger"])

    def test_delete(self) -> None:
        """Confirm, then delete."""
        url = self.url("config-delete", self.v1.pk)
        self.assertContains(self.client.get(url, **HTMX), "Delete version")
        response = self.client.post(url, **HTMX)
        self.assertIn("spine1 v1 deleted", response["HX-Trigger"])
        self.assertFalse(NodeConfig.objects.filter(pk=self.v1.pk).exists())

    def test_reset(self) -> None:
        """Reset all, back on the node shown."""
        url = self.url("configs-reset")
        self.assertContains(self.client.get(f"{url}?node=spine1", **HTMX), "Reset all")
        response = self.client.post(url, {"node": "spine1"}, **HTMX)
        self.assertIn("template defaults", response["HX-Trigger"])
        self.assertContains(response, "<b>v2</b>", html=False)
        self.assertFalse(self.lab.nodes.exclude(startup_choice="template").exists())

    def test_map_panel_links_to_versions(self) -> None:
        """The node panel of the map links to the tab."""
        response = self.client.get(self.url("map-panel") + f"?device=node-{self.spine1.pk}", **HTMX)
        self.assertContains(response, "?tab=configs&amp;node=spine1")
        # The tab bar follows: the link opens the Configurations tab (static/js/main.js).
        self.assertContains(response, 'data-tab-for="lab-tab-configs"')
        page = self.client.get(self.url("detail"))
        self.assertContains(page, 'id="lab-tab-configs"')

    def test_tab_order(self) -> None:
        """Configurations follows Access, and the Packs tab (provisioning 2.7) follows it."""
        keys = [key for key, _label in TABS]
        self.assertEqual(keys.index("configs"), keys.index("access") + 1)
        self.assertEqual(keys.index("packs"), keys.index("configs") + 1)
        self.assertEqual(keys.index("activity"), keys.index("packs") + 1)


class ConfigEditTests(_MediaMixin, _LabData, TestCase):
    """Edit the text of a configuration in the browser."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two versions of spine1 and a reader."""
        super().setUpTestData()
        cls.v1 = add_version(cls.spine1, b"hostname spine1\n", ORIGIN.STOP, cls.owner).config
        cls.v2 = add_version(cls.spine1, b"hostname s1\nntp\n", ORIGIN.MANUAL, cls.owner).config
        cls.reader = make_user("thomas", Role.VIEWER)
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def url(self, node, source=None) -> str:
        """Return the edit URL of ``node``, from the version ``source``."""
        url = reverse("labs:config-edit", args=[self.lab.pk, node.pk])
        return f"{url}?from={source.pk}" if source is not None else url

    def test_dialog_prefilled(self) -> None:
        """The latest version by default, another one with ``?from=``; the tab offers it."""
        response = self.client.get(self.url(self.spine1), **HTMX)
        self.assertContains(response, "hostname s1\nntp\n")
        self.assertContains(response, "From v2.")
        response = self.client.get(self.url(self.spine1, self.v1), **HTMX)
        self.assertContains(response, "hostname spine1\n</textarea>")
        tab = self.client.get(
            reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs&node=spine1"
        )
        self.assertContains(tab, self.url(self.spine1))
        self.assertContains(tab, self.url(self.spine1, self.v1))

    def test_save_new_version(self) -> None:
        """The edited text is the next version (origin "Edited in NetStudio"), CRLF made LF; the
        same text saves nothing; an empty text is refused."""
        data = {"content": "hostname s1\r\nntp\r\nlogging on\r\n", "comment": "logging"}
        response = self.client.post(self.url(self.spine1), data, **HTMX)
        self.assertEqual(response.status_code, 200)
        latest = NodeConfig.objects.filter(node=self.spine1).order_by("-version").first()
        self.assertEqual(
            (latest.version, latest.content, latest.origin, latest.comment),
            (3, "hostname s1\nntp\nlogging on\n", "edit", "logging"),
        )
        self.client.post(self.url(self.spine1), data, **HTMX)
        self.assertEqual(NodeConfig.objects.filter(node=self.spine1).count(), 3)
        response = self.client.post(self.url(self.spine1), {"content": "  \n"}, **HTMX)
        self.assertContains(response, "The configuration is empty.", status_code=422)

    def test_reader_and_app_refused(self) -> None:
        """Read access cannot edit; an app has no configuration."""
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(self.url(self.spine1), **HTMX).status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url(self.app1), **HTMX).status_code, 404)
