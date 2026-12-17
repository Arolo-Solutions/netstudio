"""Import of a zip, library images, ``exec`` and re-addressing."""

import io
import zipfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image
from apps.hosts.models import Host
from apps.labs.models import Lab, Node, NodeConfig
from apps.labs.services.clab import import_lab, parse_clab_yaml, readdress
from apps.labs.services.clab_files import (
    MAX_CONFIG_BYTES,
    MAX_ZIP_MEMBERS,
    FileRefused,
    read_clab_zip,
)
from apps.labs.services.configs import add_version, export_zip
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import SRL_IMAGE, make_templates

HTMX = {"HTTP_HX_REQUEST": "true"}

TOPOLOGY = """
name: zipped
mgmt:
  network: clab-mgmt
  ipv4-subnet: 172.31.0.0/24
topology:
  defaults:
    exec:
      - echo default
  kinds:
    nokia_srlinux:
      startup-config: configs/__default.cfg
  nodes:
    r1:
      kind: nokia_srlinux
      mgmt-ipv4: 172.31.0.20
      startup-config: configs/r1.cfg
      exec:
        - ip route add default via 10.0.0.1
        - echo up
    r2:
      kind: nokia_srlinux
      mgmt-ipv4: 172.31.0.21
    r3:
      kind: nokia_srlinux
      startup-config: |
        set / system name host-name r3
        set / interface mgmt0 subinterface 0 ipv4 address 172.31.0.22/24
    app:
      kind: linux
"""


def make_zip(files: dict[str, bytes | str], members: list[zipfile.ZipInfo] | None = None) -> bytes:
    """Return a zip of ``files`` (path: content)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        for info in members or []:
            archive.writestr(info, b"x")
    return buffer.getvalue()


class ZipFilesTests(TestCase):
    """``read_clab_zip`` and ``ClabFiles.read_text``: layout, paths, limits."""

    def test_topology_at_the_root_or_in_one_folder(self) -> None:
        """The .clab.yml is found at the root, else in a single folder (Finder zips)."""
        files = read_clab_zip(make_zip({"lab.clab.yml": "name: a\n", "configs/r1.cfg": "x"}))
        self.assertEqual(
            (files.topology_path, files.folder, files.text), ("lab.clab.yml", "", "name: a\n")
        )
        files = read_clab_zip(
            make_zip({"lab/lab.clab.yml": "name: b\n", "__MACOSX/lab/._lab.clab.yml": "junk"})
        )
        self.assertEqual(files.folder, "lab")

    def test_refused_layouts(self) -> None:
        """No topology, several, not a zip."""
        cases = {
            make_zip({"a/b/lab.clab.yml": "x", "readme.md": "x"}): "no .clab.yml",
            make_zip({"a.clab.yml": "x", "b.clab.yaml": "x"}): "several topology files",
            b"not a zip": "not a zip archive",
        }
        for data, message in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(FileRefused, message):
                read_clab_zip(data)

    def test_paths_stay_in_the_folder(self) -> None:
        """No absolute path, no ``..`` out of the folder of the topology, no missing file."""
        files = read_clab_zip(
            make_zip(
                {
                    "lab/lab.clab.yml": "name: x\n",
                    "lab/configs/r1.cfg": "hostname r1\n",
                    "secret.txt": "outside\n",
                }
            )
        )
        self.assertEqual(files.read_text("configs/r1.cfg"), "hostname r1\n")
        self.assertEqual(files.read_text("./configs/../configs/r1.cfg"), "hostname r1\n")
        for reference in ("../secret.txt", "/etc/passwd", "~/x.cfg", "configs/r2.cfg"):
            with self.subTest(reference=reference), self.assertRaises(FileRefused):
                files.read_text(reference)

    def test_text_only_and_size(self) -> None:
        """A binary file and one past 10 MB (from its header) are refused."""
        files = read_clab_zip(
            make_zip(
                {
                    "lab.clab.yml": "name: x\n",
                    "bin.cfg": b"\x00\x01binary",
                    "big.cfg": b"a" * (MAX_CONFIG_BYTES + 1),
                }
            )
        )
        with self.assertRaisesRegex(FileRefused, "not a text file"):
            files.read_text("bin.cfg")
        with self.assertRaisesRegex(FileRefused, "larger than 10 MB"):
            files.read_text("big.cfg")

    def test_zip_bomb_and_entry_count(self) -> None:
        """Uncompressed sizes are checked from the headers before anything is read."""
        bomb = make_zip({"lab.clab.yml": "name: x\n", "bomb.cfg": b"\0" * (201 * 1024 * 1024)})
        self.assertLess(len(bomb), 1024 * 1024)
        with self.assertRaisesRegex(FileRefused, "200 MB once decompressed"):
            read_clab_zip(bomb)
        many = make_zip({f"f{index}": "" for index in range(MAX_ZIP_MEMBERS + 1)})
        with self.assertRaisesRegex(FileRefused, "entries"):
            read_clab_zip(many)


class ParseWithFilesTests(TestCase):
    """``parse_clab_yaml`` with the files of a zip: startup-config, exec, images."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The test templates and library."""
        make_templates()

    def parse(self, text: str = TOPOLOGY, files: dict | None = None):
        """Parse ``text`` with the zip of ``files`` (None: a plain .clab.yml)."""
        if files is None:
            return parse_clab_yaml(text)
        bundle = read_clab_zip(make_zip({"zipped.clab.yml": text, **files}))
        return parse_clab_yaml(bundle.text, bundle)

    def test_startup_configs_node_kind_inline(self) -> None:
        """The node file, else the kind default; inline text as it is; apps keep nothing."""
        result = self.parse(
            files={"configs/r1.cfg": "r1 config\n", "configs/__default.cfg": "kind default\n"}
        )
        self.assertEqual(result.errors, [])
        self.assertEqual(result.startup_configs["r1"], "r1 config\n")
        self.assertEqual(result.startup_configs["r2"], "kind default\n")
        self.assertTrue(result.startup_configs["r3"].startswith("set / system name host-name r3"))
        self.assertNotIn("app", result.startup_configs)
        titles = [notice.title for notice in result.warnings]
        self.assertFalse(any(title.startswith("startup-config") for title in titles), titles)

    def test_missing_file_is_a_warning(self) -> None:
        """A file the zip does not have is named; the other nodes keep theirs."""
        result = self.parse(files={"configs/r1.cfg": "r1 config\n"})
        notices = {n.title: n.detail for n in result.warnings}
        self.assertIn(
            "configs/__default.cfg is not in the zip.",
            notices["startup-config: not imported on r2"],
        )
        self.assertEqual(result.startup_configs["r1"], "r1 config\n")

    def test_plain_file_keeps_the_warning(self) -> None:
        """A .clab.yml alone: file paths are not imported, inline text is."""
        result = self.parse()
        titles = [notice.title for notice in result.warnings]
        self.assertIn("startup-config: not imported on r1 and r2", titles)
        self.assertEqual(list(result.startup_configs), ["r3"])

    def test_exec_node_then_defaults(self) -> None:
        """exec of the node, else of its kind, else of the defaults; no warning."""
        result = self.parse()
        nodes = {node["name"]: node for node in result.payload["nodes"]}
        self.assertEqual(nodes["r1"]["exec"], ["ip route add default via 10.0.0.1", "echo up"])
        self.assertEqual(nodes["r2"]["exec"], ["echo default"])
        self.assertFalse(any(n.title.startswith("exec") for n in result.warnings))

    def test_image_matched_on_repository_and_tag(self) -> None:
        """A short reference takes the library image ending with it, on a ``/`` boundary."""
        make_image("registry.example.com/netos/srlinux", "24.10.1")
        make_image("registry.example.com/netos/vrnetlab/vr-sros", "24.10.1")
        text = (
            "name: x\ntopology:\n  nodes:\n"
            "    a: {kind: nokia_srlinux, image: srlinux:24.10.1}\n"
            "    b: {kind: nokia_srlinux, image: vrnetlab/vr-sros:24.10.1}\n"
            "    c: {kind: nokia_srlinux, image: registry.example.org/linux:24.10.1}\n"
            f"    d: {{kind: nokia_srlinux, image: '{SRL_IMAGE}'}}\n"
        )
        result = parse_clab_yaml(text)
        images = {node["name"]: node["image_reference"] for node in result.payload["nodes"]}
        self.assertEqual(images["a"], "registry.example.com/netos/srlinux:24.10.1")
        self.assertEqual(images["b"], "registry.example.com/netos/vrnetlab/vr-sros:24.10.1")
        self.assertEqual(images["d"], SRL_IMAGE)
        notices = {n.title: n.detail for n in result.warnings}
        UNMATCHED = (  # noqa: N806
            "Images not in the library, template default used: c "
            "registry.example.org/linux:24.10.1 → ghcr.io/nokia/srlinux:25.10.5"
        )
        self.assertIn(
            "Images taken from the library: a srlinux:24.10.1 → "
            "registry.example.com/netos/srlinux:24.10.1, b vrnetlab/vr-sros:24.10.1 → "
            "registry.example.com/netos/vrnetlab/vr-sros:24.10.1",
            notices,
        )
        # "/linux:24.10.1" is not "srlinux:24.10.1": the match is on a / boundary.
        self.assertEqual(images["c"], "ghcr.io/nokia/srlinux:25.10.5", "the template default")
        self.assertIn(
            "c: registry.example.org/linux:24.10.1 matches no image of the library",
            notices[UNMATCHED],
        )
        self.assertIn(
            "template default ghcr.io/nokia/srlinux:25.10.5",
            notices[UNMATCHED],
        )

    def test_image_a_registry_can_give_is_kept(self) -> None:
        """An image the library lacks that Docker Hub (a bare name) or a declared registry can
        give is kept: the lab start pulls it, the import says so."""
        text = (
            "name: x\ntopology:\n  nodes:\n"
            "    a: {kind: nokia_srlinux, image: 'postgres:18-alpine'}\n"
        )
        result = parse_clab_yaml(text)
        self.assertEqual(result.payload["nodes"][0]["image_reference"], "postgres:18-alpine")
        notices = {n.title: n.detail for n in result.warnings}
        self.assertIn(
            "a: postgres:18-alpine is not in the library, the start looks for it in Arolo registry",
            notices["Images pulled at the start: a postgres:18-alpine"],
        )
        self.assertNotIn("Images not in the library", " ".join(notices))

    def test_several_matches_prefer_the_template(self) -> None:
        """Several library images match: one the template allows wins, with a warning."""
        make_image("registry.one/netos/ceos", "4.35.3F")
        make_image("registry.two/netos/ceos", "4.35.3F")
        make_template(
            "cEOS",
            kind=Template.Kind.ARISTA_CEOS,
            default_image="registry.two/netos/ceos:4.35.3F",
            if_pattern="eth{n}",
        )
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    a: {kind: ceos, image: ceos:4.35.3F}\n"
        )
        self.assertEqual(
            result.payload["nodes"][0]["image_reference"], "registry.two/netos/ceos:4.35.3F"
        )
        self.assertIn(
            "image: several library images match on a", [n.title for n in result.warnings]
        )


class ReaddressTests(TestCase):
    """``readdress``: the subnet reserved at import, fixed addresses moved into it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host with the 172.20.0.0/16 pool, a lab already on its first /24."""
        make_templates()
        cls.owner = make_user("alice")
        cls.host = make_host()
        make_lab(cls.owner, cls.host, "first", mgmt_subnet="172.20.0.0/24")

    def run_import(self, text: str, configs: dict | None = None):
        """Parse ``text``, readdress and import it as lab ``x``; return the result and lab."""
        result = parse_clab_yaml(text)
        result.startup_configs.update(configs or {})
        lab = Lab(name="x", host=self.host)
        readdress(result, lab)
        import_lab(result, lab, self.owner, startup_configs=result.startup_configs)
        return result, lab

    def test_addresses_moved_keeping_the_last_byte(self) -> None:
        """Outside the pool: moved into the reserved subnet; the old ones in configs listed."""
        result, lab = self.run_import(
            TOPOLOGY.replace("startup-config: configs/__default.cfg", "cpu: 1"),
            {"r1": "interface mgmt0\n address 172.31.0.20/24\n gateway 172.31.0.1\n"},
        )
        self.assertEqual(lab.mgmt_subnet, "172.20.1.0/24")
        addresses = dict(lab.nodes.values_list("name", "mgmt_ipv4"))
        self.assertEqual((addresses["r1"], addresses["r2"]), ("172.20.1.20", "172.20.1.21"))
        self.assertEqual(lab.nodes.get(name="r1").mgmt_mode, Node.MgmtMode.FIXED)
        titles = [notice.title for notice in result.warnings]
        self.assertIn(
            "Management addresses moved into 172.20.1.0/24: r1 172.31.0.20 → 172.20.1.20,"
            " r2 172.31.0.21 → 172.20.1.21",
            titles,
        )
        self.assertIn(
            "Startup configurations with an old management address:"
            " r1 (172.31.0.1, 172.31.0.20), r3 (172.31.0.22)",
            titles,
        )
        self.assertEqual(
            lab.nodes.get(name="r1").configs.get().content.splitlines()[1],
            " address 172.31.0.20/24",
        )

    def test_addresses_in_a_free_block_are_kept(self) -> None:
        """Every fixed address in one free block of the pool: that block, nothing moves."""
        result, lab = self.run_import(
            "name: x\ntopology:\n  nodes:\n    a: {kind: linux, mgmt-ipv4: 172.20.7.30}\n"
        )
        self.assertEqual(lab.mgmt_subnet, "172.20.7.0/24")
        self.assertEqual(lab.nodes.get().mgmt_ipv4, "172.20.7.30")
        self.assertFalse(any("moved" in n.title for n in result.warnings))

    def test_gateway_and_clash_become_automatic(self) -> None:
        """An address that would be the gateway, or another node's, becomes Automatic."""
        result, lab = self.run_import(
            "name: x\ntopology:\n  nodes:\n"
            "    a: {kind: linux, mgmt-ipv4: 10.0.0.1}\n"
            "    b: {kind: linux, mgmt-ipv4: 10.0.0.30}\n"
            "    c: {kind: linux, mgmt-ipv4: 10.9.9.30}\n"
        )
        modes = dict(lab.nodes.values_list("name", "mgmt_mode"))
        self.assertEqual(modes, {"a": "auto", "b": "fixed", "c": "auto"})
        self.assertIn(
            "Fixed management addresses made automatic: a (10.0.0.1), c (10.9.9.30)",
            [notice.title for notice in result.warnings],
        )

    def test_no_subnet_falls_back_to_automatic(self) -> None:
        """A host without a valid pool: every fixed address becomes Automatic, with a warning."""
        host = make_host("no-pool", mgmt_pool="")
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    a: {kind: linux, mgmt-ipv4: 10.0.0.30}\n"
        )
        lab = Lab(name="x", host=host)
        readdress(result, lab)
        import_lab(result, lab, self.owner)
        self.assertEqual((lab.mgmt_subnet, lab.nodes.get().mgmt_mode), ("", "auto"))
        self.assertIn(
            "Fixed management addresses not kept on a", [n.title for n in result.warnings]
        )


class ImportZipViewTests(TestCase):
    """The Import dialog with a zip: versions of origin Import, Export then Import."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab user, a host, the templates."""
        cls.user = make_user("writer")
        cls.host = make_host(status=Host.Status.ONLINE)
        make_templates()

    def post(self, data: bytes, name: str = "zipped.zip", lab_name: str = ""):
        """Post ``data`` to the Import dialog."""
        self.client.force_login(self.user)
        upload = SimpleUploadedFile(name, data, content_type="application/zip")
        return self.client.post(
            "/labs/import", {"file": upload, "host": self.host.pk, "name": lab_name}, **HTMX
        )

    def test_zip_import(self) -> None:
        """startup-config files become version 1 of their node, origin Import."""
        data = make_zip(
            {
                "zipped/zipped.clab.yml": TOPOLOGY,
                "zipped/configs/r1.cfg": "r1 config\n",
                "zipped/configs/__default.cfg": "kind default\n",
            }
        )
        response = self.post(data)
        self.assertEqual(response.status_code, 204)
        lab = Lab.objects.get(name="zipped")
        versions = {
            config.node.name: (config.version, config.origin, config.content)
            for config in NodeConfig.objects.filter(node__lab=lab).select_related("node")
        }
        self.assertEqual(versions["r1"], (1, NodeConfig.Origin.IMPORT, "r1 config\n"))
        self.assertEqual(versions["r2"][2], "kind default\n")
        self.assertIn("r3", versions)
        self.assertEqual(lab.mgmt_subnet, "172.20.0.0/24")
        self.assertEqual(lab.nodes.get(name="r1").mgmt_ipv4, "172.20.0.20")

    def test_zip_import_router_without_extraction(self) -> None:
        """An XRd startup-config becomes its version 1 too."""
        xrd = make_template(
            "Cisco XRd import",
            kind=Template.Kind.CISCO_XRD,
            default_image="xrd:24.4.1",
            config_extraction=False,
        )
        self.assertFalse(xrd.config_extraction)
        topology = (
            "name: xr\ntopology:\n  nodes:\n"
            "    pe1: {kind: cisco_xrd, image: xrd:24.4.1, startup-config: configs/pe1.cfg}\n"
        )
        data = make_zip({"xr.clab.yml": topology, "configs/pe1.cfg": "hostname pe1\n"})
        self.assertEqual(self.post(data).status_code, 204)
        config = NodeConfig.objects.get(node__lab__name="xr", node__name="pe1")
        self.assertEqual(
            (config.version, config.origin, config.content),
            (1, NodeConfig.Origin.IMPORT, "hostname pe1\n"),
        )

    def test_refused_zip(self) -> None:
        """A zip without topology comes back on the file field."""
        response = self.post(make_zip({"readme.md": "x"}))
        self.assertContains(response, "The zip has no .clab.yml", status_code=422)

    def test_export_then_import(self) -> None:
        """Export, then Import of the zip: same topology, same saved text (escaping undone)."""
        owner = make_user("alice")
        source = make_lab(owner, self.host, "source")
        payload = parse_clab_yaml(
            "name: source\ntopology:\n  nodes:\n    r1: {kind: nokia_srlinux, exec: [echo hi]}\n"
        ).payload
        save_topology(source, payload, owner, None)
        text = '{"system": {"name": "{{ .ShortName }}", "home": "${HOME}"}}\n'
        add_version(source.nodes.get(), text.encode(), NodeConfig.Origin.UPLOAD, owner)
        response = self.post(export_zip(source), "source.zip", "copy")
        self.assertEqual(response.status_code, 204)
        copy = Lab.objects.get(name="copy")
        node = copy.nodes.get()
        self.assertEqual(node.exec, ["echo hi"])
        self.assertEqual(node.configs.get().content, text)
