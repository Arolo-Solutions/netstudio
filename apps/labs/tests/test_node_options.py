"""containerlab node parameters of the Advanced section of the studio.

Type, credentials, license, entrypoint, cmd, startup delay, wait-for, enforce and suppress of
the startup configuration, the advanced map and the node files: model and validation, studio
payload round trip, rendering (golden file), import precedence, Duplicate, Export and deploy.
"""

import base64
import io
import os
import zipfile
from pathlib import Path

import yaml
from django.test import TestCase

from apps.labs.models import Lab, Node, NodeConfig, NodeFile
from apps.labs.services.clab import import_lab, parse_clab_yaml, render_clab_yaml
from apps.labs.services.clab_files import HostFiles, read_clab_zip
from apps.labs.services.configs import export_zip
from apps.labs.services.duplicate import duplicate_lab
from apps.labs.services.node_options import (
    advanced_problems,
    file_name_problem,
    parse_advanced_text,
)
from apps.labs.services.topology import (
    TopologyInvalid,
    lab_payload,
    parse_payload,
    save_topology,
    validate,
)
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import make_templates, node, payload

GOLDEN = Path(__file__).parent / "golden" / "options.clab.yml"
LAUNCH = "#!/usr/bin/env python3\nprint('patched launch')\n"


def options_node(node_id="new-1", name="fw1", **fields) -> dict:
    """A payload node with every advanced parameter set."""
    values = {
        "type": "ixr-d2l",
        "credentials": {"username": "admin", "password": "Secret-12chars"},
        "license": {"filename": "srl.key", "content": "LICENSE-TEXT\n"},
        "entrypoint": "/launch.py",
        "cmd": "--trace",
        "startup_delay": 30,
        "stages": {"create": {"wait-for": [{"node": "r2", "stage": "healthy"}]}},
        "enforce_startup_config": True,
        "suppress_startup_config": False,
        "advanced": {
            "labels": {"team": "noc"},
            "shm-size": "512MB",
            "restart-policy": "no",
            "cap-add": ["NET_ADMIN"],
            "dns": {"servers": ["1.1.1.1"]},
        },
        "files": [
            {
                "id": "new-f1",
                "name": "launch.py",
                "path": "/launch.py",
                "read_only": True,
                "encoding": "text",
                "content": LAUNCH,
            },
            {
                "id": "new-f2",
                "name": "blob.bin",
                "path": "/etc/blob.bin",
                "read_only": False,
                "encoding": "base64",
                "content": base64.b64encode(b"\x00\x01\xff").decode(),
            },
        ],
    }
    values.update(fields)
    return node(node_id, name, **values)


class OptionsTestCase(TestCase):
    """A host, an owner and the test templates."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Templates srl (router) and linux (app)."""
        cls.host = make_host()
        cls.owner = make_user("alice")
        cls.templates = make_templates()

    def save(self, lab: Lab, nodes: list[dict]):
        """Save ``nodes`` as the topology of ``lab``, at its current version."""
        version = lab.topology_version or None
        return save_topology(lab, payload(nodes, version=version), self.owner, version)

    def options_lab(self, name: str = "opts") -> Lab:
        """A lab with fw1 (every parameter) and r2."""
        lab = make_lab(self.owner, self.host, name)
        self.save(lab, [options_node(), node("new-2", "r2")])
        return lab


class ModelAndValidationTests(OptionsTestCase):
    """What is stored, encrypted, and what validation refuses."""

    def test_stored_and_encrypted(self) -> None:
        """Fields saved; password and license encrypted; files as rows."""
        lab = self.options_lab()
        fw1 = lab.nodes.get(name="fw1")
        self.assertEqual(fw1.clab_type, "ixr-d2l")
        self.assertEqual(fw1.credentials_username, "admin")
        self.assertNotIn("Secret", fw1.credentials_password_encrypted)
        self.assertEqual(fw1.credentials_password, "Secret-12chars")
        self.assertNotIn("LICENSE", fw1.license_encrypted)
        self.assertEqual((fw1.get_license(), fw1.license_filename), ("LICENSE-TEXT\n", "srl.key"))
        self.assertEqual(fw1.login_hint, "admin / Secret-12chars")
        files = {row.name: row for row in fw1.files.all()}
        self.assertEqual(bytes(files["launch.py"].content), LAUNCH.encode())
        self.assertEqual(bytes(files["blob.bin"].content), b"\x00\x01\xff")
        self.assertFalse(files["blob.bin"].read_only)
        self.assertTrue(validate(lab).ok, validate(lab).errors)

    def test_advanced_allow_list(self) -> None:
        """Types checked; refused keys, own-field keys and unknown keys are errors."""
        self.assertEqual(
            advanced_problems(
                {
                    "user": "root",
                    "sysctls": {"net.ipv4.ip_forward": 1},
                    "devices": ["/dev/net/tun"],
                    "healthcheck": {"test": ["CMD-SHELL", "true"], "interval": 5},
                    "aliases": ["r1.example.com"],
                    "mgmt-ipv6": "3fff:172:20:20::100",
                    "restart-policy": "unless-stopped",
                }
            ),
            [],
        )
        cases = {
            "privileged": True,
            "binds": ["/etc:/etc"],
            "env-files": ["x"],
            "runtime": "podman",
            "pid-mode": "host",
            "cgroup-parent": "x",
            "cgroupns-mode": "host",
            "security-opts": ["seccomp=unconfined"],
            "exec": ["ls"],
            "tmpfs": {"/run": "rw"},
            "devices": ["/etc/passwd"],
            "cap-add": ["net admin"],
            "shm-size": "lots",
            "restart-policy": "sometimes",
            "mgmt-ipv6": "10.0.0.1",
            "dns": {"servers": ["nope"]},
            "labels": {"a b": "c"},
            "healthcheck": {"test": "true"},
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                self.assertEqual(len(advanced_problems({key: value})), 1, key)
        self.assertIn("gives access to the host", advanced_problems({"privileged": True})[0])

    def test_reserved_labels(self) -> None:
        """A label NetStudio sets itself (netstudio.lab and the like) is refused by name."""
        self.assertEqual(advanced_problems({"labels": {"team": "noc", "netstudio": "x"}}), [])
        for key in ("netstudio.lab", "netstudio.volume", "NetStudio.Probe", "netstudio.other"):
            with self.subTest(key=key):
                problems = advanced_problems({"labels": {"team": "noc", key: "1"}})
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(key, problems[0])
                self.assertIn("NetStudio sets the labels that start with netstudio.", problems[0])

    def test_reserved_label_is_a_validation_error(self) -> None:
        """The studio validation reports the reserved label on the advanced field."""
        lab = make_lab(self.owner, self.host, "reserved")
        saved = self.save(lab, [options_node(advanced={"labels": {"netstudio.lab": "999"}})])
        issues = [i for i in saved.validation.errors if i.field == "advanced"]
        self.assertEqual([i.code for i in issues], ["invalid_advanced"])
        self.assertIn("netstudio.lab", issues[0].message)

    def test_advanced_text(self) -> None:
        """YAML or JSON typed in the studio; ``restart-policy: no`` stays the text no."""
        self.assertEqual(
            parse_advanced_text("restart-policy: no\n"), ({"restart-policy": "no"}, "")
        )
        self.assertEqual(parse_advanced_text('{"user": "root"}')[0], {"user": "root"})
        self.assertIsNone(parse_advanced_text("- a list")[0])
        self.assertIsNone(parse_advanced_text("a: [")[0])

    def test_validation_errors(self) -> None:
        """Each field reports on itself; host access and bad shapes never save."""
        lab = make_lab(self.owner, self.host, "bad")
        bad = options_node(
            stages={"create": {"wait-for": [{"node": "ghost", "stage": "healthy"}]}},
            advanced={"privileged": True},
            suppress_startup_config=True,
        )
        saved = self.save(lab, [bad])
        fields = {issue.field for issue in saved.validation.errors}
        self.assertTrue({"stages", "advanced", "suppress_startup_config"} <= fields, fields)
        for field, value in (
            ("credentials", {"username": "", "password": "x"}),
            ("advanced", "a: ["),
            ("license", {"filename": "x", "content": "  "}),
            ("entrypoint", "a\nb"),
        ):
            with self.subTest(field=field), self.assertRaises(TopologyInvalid) as caught:
                self.save(lab, [options_node(id=lab.nodes.get().pk, **{field: value})])
            self.assertIn(field, {issue.field for issue in caught.exception.result.blocking})
        files = [
            {"id": "new-a", "name": "../x", "path": "/x", "content": ""},
            {"id": "new-b", "name": "y", "path": "relative", "content": ""},
            {"id": "new-c", "name": "z", "path": "/z", "encoding": "base64", "content": "!!"},
            {"id": "new-d", "name": "big", "path": "/big", "content": "x" * (1024 * 1024 + 1)},
            {"id": "new-e", "name": "z", "path": "/z2", "content": ""},
        ]
        with self.assertRaises(TopologyInvalid) as caught:
            self.save(lab, [options_node(id=lab.nodes.get().pk, files=files)])
        codes = {issue.code for issue in caught.exception.result.blocking}
        self.assertTrue(
            {
                "invalid_file_name",
                "invalid_file_path",
                "invalid_file_content",
                "too_large",
                "file_name_used_twice",
            }
            <= codes,
            codes,
        )

    def test_file_name_with_a_trailing_newline(self) -> None:
        """A node file name ending with a newline is refused like any other character."""
        self.assertEqual(file_name_problem("startup.cfg"), "")
        self.assertNotEqual(file_name_problem("startup.cfg\n"), "")


class PayloadTests(OptionsTestCase):
    """The studio payload carries the fields, never the license text."""

    def test_round_trip(self) -> None:
        """lab_payload gives back what was saved; saving it again changes nothing."""
        lab = self.options_lab()
        data = lab_payload(lab)
        fw1 = next(item for item in data["nodes"] if item["name"] == "fw1")
        self.assertEqual(fw1["license"], {"filename": "srl.key"})
        self.assertNotIn("LICENSE-TEXT", str(data))
        self.assertEqual(fw1["credentials"], {"username": "admin", "password": "Secret-12chars"})
        self.assertEqual(fw1["advanced"]["restart-policy"], "no")
        self.assertEqual([f["encoding"] for f in fw1["files"]], ["base64", "text"])
        self.assertEqual(parse_payload(lab_payload(lab)), parse_payload(data))
        save_topology(lab, data, self.owner, data["expected_version"])
        fw1_row = lab.nodes.get(name="fw1")
        self.assertEqual(fw1_row.get_license(), "LICENSE-TEXT\n", "a file name keeps the license")
        self.assertEqual(fw1_row.files.count(), 2)
        data = lab_payload(lab)
        fw1 = next(item for item in data["nodes"] if item["name"] == "fw1")
        fw1["license"] = None
        fw1["files"] = [f for f in fw1["files"] if f["name"] == "launch.py"]
        fw1["advanced"] = "user: root\n"
        save_topology(lab, data, self.owner, data["expected_version"])
        fw1_row.refresh_from_db()
        self.assertEqual((fw1_row.license_encrypted, fw1_row.advanced), ("", {"user": "root"}))
        self.assertEqual(list(fw1_row.files.values_list("name", flat=True)), ["launch.py"])

    def test_deployed_lab_round_trip(self) -> None:
        """The stored payload of a deployed lab saves unchanged (only forwards may differ)."""
        lab = self.options_lab()
        Lab.objects.filter(pk=lab.pk).update(state=Lab.State.RUNNING)
        lab.refresh_from_db()
        data = lab_payload(lab)
        save_topology(lab, data, self.owner, data["expected_version"])


class RenderTests(OptionsTestCase):
    """The generated file: golden file, license only for a start, suppress and enforce."""

    def test_golden_file(self) -> None:
        """Every parameter rendered in a deterministic order (``options.clab.yml``)."""
        lab = self.options_lab()
        lab.mgmt_subnet = "172.20.9.0/24"
        lab.save(update_fields=["mgmt_subnet"])
        text = render_clab_yaml(lab, {"fw1": "configs/fw1.cfg"}, {"fw1": "licenses/fw1.lic"})
        if os.environ.get("UPDATE_GOLDEN"):
            GOLDEN.write_text(text)
        self.assertEqual(text, GOLDEN.read_text())

    def test_license_and_startup_options(self) -> None:
        """license: only when the start passes it; enforce with a chosen version; suppress."""
        lab = self.options_lab()
        nodes = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]
        self.assertNotIn("license", nodes["fw1"])
        self.assertNotIn("enforce-startup-config", nodes["fw1"], "no startup-config: no enforce")
        r2 = lab.nodes.get(name="r2")
        config = NodeConfig.objects.create(node=r2, version=1, content="x", sha256="0" * 64)
        r2.startup_choice, r2.startup_version = Node.StartupChoice.VERSION, config
        r2.save()
        nodes = yaml.safe_load(render_clab_yaml(lab, {"r2": "configs/r2.cfg"}))["topology"]["nodes"]
        self.assertIs(nodes["r2"]["enforce-startup-config"], True)
        r2.suppress_startup_config = True
        r2.save()
        from apps.labs.services.clab import startup_file_paths

        self.assertNotIn("r2", startup_file_paths(lab))
        nodes = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]
        self.assertIs(nodes["r2"]["suppress-startup-config"], True)

    def test_template_defaults(self) -> None:
        """An empty node override renders the template type and credentials."""
        srl = self.templates["srl"]
        srl.clab_type = "ixr-h2"
        srl.credentials_username = "admin"
        srl.credentials_password = "NokiaSrl1!"
        srl.save()
        lab = make_lab(self.owner, self.host, "defaults")
        self.save(lab, [node("new-1", "r1")])
        entry = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]["r1"]
        self.assertEqual(entry["type"], "ixr-h2")
        self.assertEqual(entry["credentials"], {"username": "admin", "password": "NokiaSrl1!"})
        self.assertEqual(lab.nodes.get().login_hint, "admin / NokiaSrl1!")


ZIP_TOPOLOGY = """name: imported
topology:
  defaults:
    env: {A: defaults, B: defaults}
    labels: {site: par, tier: lab}
    cmd: default-cmd
    binds:
      - common.txt:/etc/common.txt:ro
  kinds:
    nokia_srlinux:
      type: ixr-d3
      env: {B: kind}
      labels: {tier: kind}
      license: srl.key
      credentials: {username: kind-user, password: kind-pass}
      startup-delay: 10
  nodes:
    r1:
      kind: nokia_srlinux
      env: {C: node}
      credentials: {username: admin, password: node-pass, identity-file: ~/.ssh/id}
      cmd: node-cmd
      entrypoint: /launch.py
      stages:
        create:
          wait-for:
            - {node: r2, stage: healthy}
        configure:
          exec:
            - command: ls
              target: host
      enforce-startup-config: true
      sysctls: {net.ipv4.ip_forward: 1}
      restart-policy: no
      privileged: true
      runtime: podman
      shm-size: lots
      binds:
        - fortigate-launch.py:/launch.py:ro
        - /etc/hosts:/etc/hosts
        - __clabDir__/x:/x
        - missing.txt:/missing
        - other.txt:/etc/common.txt
    r2:
      kind: nokia_srlinux
      suppress-startup-config: true
"""


def make_zip(files: dict[str, bytes | str]) -> bytes:
    """Return a zip of ``files``."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


class ImportTests(OptionsTestCase):
    """Import precedence (node > kind > defaults, maps merged) and node files from the zip."""

    def parse(self):
        """Parse the zip of ``ZIP_TOPOLOGY`` and its files."""
        files = read_clab_zip(
            make_zip(
                {
                    "lab/imported.clab.yml": ZIP_TOPOLOGY,
                    "lab/fortigate-launch.py": LAUNCH,
                    "lab/common.txt": "common\n",
                    "lab/other.txt": "other\n",
                    "lab/srl.key": "KIND-LICENSE\n",
                }
            )
        )
        return parse_clab_yaml(files.text, files)

    def test_precedence(self) -> None:
        """Values of the node, else the kind, else the defaults; env and labels merged."""
        result = self.parse()
        self.assertEqual(result.errors, [])
        r1, r2 = result.payload["nodes"]
        self.assertEqual(r1["type"], "ixr-d3")
        self.assertEqual(r1["env"], {"A": "defaults", "B": "kind", "C": "node"})
        self.assertEqual(r1["advanced"]["labels"], {"site": "par", "tier": "kind"})
        self.assertEqual(r1["advanced"]["sysctls"], {"net.ipv4.ip_forward": 1})
        self.assertEqual(r1["advanced"]["restart-policy"], "no")
        self.assertNotIn("shm-size", r1["advanced"])
        self.assertEqual(r1["credentials"], {"username": "admin", "password": "node-pass"})
        self.assertEqual(r2["credentials"], {"username": "kind-user", "password": "kind-pass"})
        self.assertEqual(
            (r1["cmd"], r1["entrypoint"], r1["startup_delay"]), ("node-cmd", "/launch.py", 10)
        )
        self.assertEqual(r2["cmd"], "default-cmd")
        self.assertEqual(
            r1["stages"], {"create": {"wait-for": [{"node": "r2", "stage": "healthy"}]}}
        )
        self.assertTrue(r1["enforce_startup_config"])
        self.assertTrue(r2["suppress_startup_config"])
        self.assertEqual(r1["license"], {"filename": "srl.key", "content": "KIND-LICENSE\n"})
        titles = [notice.title for notice in result.warnings]
        for expected in (
            "privileged: ignored on r1",
            "runtime: ignored on r1",
            "shm-size: ignored on r1",
            "stages: only wait-for kept on r1",
            "credentials: identity-file ignored on r1",
            "binds: ignored on r1",
        ):
            self.assertIn(expected, titles)
        refused = next(n for n in result.warnings if n.title == "privileged: ignored on r1")
        self.assertIn("access to the host", refused.detail)
        binds = next(n for n in result.warnings if n.title == "binds: ignored on r1")
        for mount in ("/etc/hosts:/etc/hosts", "__clabDir__/x:/x", "missing.txt:/missing"):
            self.assertIn(mount, binds.detail)

    def test_reserved_labels_dropped(self) -> None:
        """A netstudio. label of the file is dropped with a warning; the other labels stay."""
        text = ZIP_TOPOLOGY.replace(
            "      env: {C: node}\n", "      env: {C: node}\n      labels: {netstudio.lab: '7'}\n"
        )
        result = parse_clab_yaml(text)
        r1 = result.payload["nodes"][0]
        self.assertEqual(r1["advanced"]["labels"], {"site": "par", "tier": "kind"})
        titles = [notice.title for notice in result.warnings]
        self.assertIn("labels: netstudio.lab ignored on r1", titles)

    def test_binds_become_node_files(self) -> None:
        """Files of the zip, bound per container path (the node wins); host paths ignored."""
        r1, r2 = self.parse().payload["nodes"]
        files = {f["path"]: f for f in r1["files"]}
        self.assertEqual(sorted(files), ["/etc/common.txt", "/launch.py"])
        self.assertEqual(files["/launch.py"]["content"], LAUNCH)
        self.assertTrue(files["/launch.py"]["read_only"])
        self.assertEqual(files["/etc/common.txt"]["content"], "other\n", "the node wins")
        self.assertFalse(files["/etc/common.txt"]["read_only"])
        self.assertEqual([f["path"] for f in r2["files"]], ["/etc/common.txt"])

    def test_import_then_render_then_import(self) -> None:
        """The imported lab saves, renders binds of its files, and imports back the same."""
        result = self.parse()
        lab = Lab(name="imported", host=self.host)
        import_lab(result, lab, self.owner)
        r1 = lab.nodes.get(name="r1")
        self.assertEqual(r1.get_license(), "KIND-LICENSE\n")
        self.assertEqual(r1.files.count(), 2)
        exported = read_clab_zip(export_zip(lab))
        self.assertNotIn("licenses/", " ".join(exported.members))
        self.assertNotIn("license", yaml.safe_load(exported.text)["topology"]["nodes"]["r1"])
        self.assertIn("files/r1/fortigate-launch.py", exported.members)
        again = parse_clab_yaml(exported.text, exported).payload["nodes"]
        files = {f["path"]: f["content"] for f in again[0]["files"]}
        self.assertEqual(files["/launch.py"], LAUNCH)
        self.assertEqual(again[0]["advanced"], result.payload["nodes"][0]["advanced"])
        self.assertEqual(again[0]["stages"], result.payload["nodes"][0]["stages"])

    def test_plain_file_and_host_files(self) -> None:
        """A .clab.yml alone keeps no file; Manage files (HostFiles) are read by reference."""
        plain = parse_clab_yaml(ZIP_TOPOLOGY)
        self.assertEqual(plain.payload["nodes"][0]["files"], [])
        self.assertIn("license: not imported on r1 and r2", [n.title for n in plain.warnings])
        host = HostFiles(
            {"fortigate-launch.py": LAUNCH.encode(), "srl.key": b"L\n"},
            {"missing.txt": "file gone from the host"},
        )
        result = parse_clab_yaml(ZIP_TOPOLOGY, host)
        r1 = result.payload["nodes"][0]
        self.assertEqual([f["path"] for f in r1["files"]], ["/launch.py"])
        binds = next(n for n in result.warnings if n.title == "binds: ignored on r1")
        self.assertIn("file gone from the host", binds.detail)


class CopyAndDeployTests(OptionsTestCase):
    """Duplicate keeps every parameter; the deploy writes license and files, sealed."""

    def test_duplicate(self) -> None:
        """Files, license, credentials and the advanced map are copied."""
        source = self.options_lab("source")
        copy = duplicate_lab(source, name="copy", host=self.host, user=self.owner)
        fw1 = copy.nodes.get(name="fw1")
        self.assertEqual(fw1.get_license(), "LICENSE-TEXT\n")
        self.assertEqual(fw1.credentials_password, "Secret-12chars")
        self.assertEqual(fw1.files.count(), 2)
        self.assertEqual(fw1.advanced["shm-size"], "512MB")
        self.assertEqual(fw1.stages, source.nodes.get(name="fw1").stages)
        self.assertEqual(NodeFile.objects.filter(node__lab=source).count(), 2)

    def test_deploy_payload(self) -> None:
        """license: rendered and its file sealed in the job row, opened for the daemon only."""
        from apps.daemonapi.views.jobs import job_json
        from apps.operations.models import Job
        from apps.operations.services.labs import start_jobs

        lab = self.options_lab()
        lab.mgmt_subnet = "172.20.9.0/24"
        lab.save(update_fields=["mgmt_subnet"])
        deploy = dict(start_jobs(lab, destroy_first=False))[Job.Type.LAB_DEPLOY]
        self.assertNotIn("LICENSE-TEXT", str(deploy))
        self.assertNotIn(base64.b64encode(b"LICENSE-TEXT\n").decode(), str(deploy))
        nodes = yaml.safe_load(deploy["yaml"])["topology"]["nodes"]
        self.assertEqual(nodes["fw1"]["license"], "licenses/fw1.lic")
        self.assertIn("files/fw1/launch.py:/launch.py:ro", nodes["fw1"]["binds"])
        self.assertIn("files/fw1/blob.bin:/etc/blob.bin", nodes["fw1"]["binds"])
        job = Job(type=Job.Type.LAB_DEPLOY, payload=deploy)
        sent = {item["path"]: item for item in job_json(job)["payload"]["files"]}
        self.assertEqual(base64.b64decode(sent["licenses/fw1.lic"]["content"]), b"LICENSE-TEXT\n")
        self.assertEqual(set(sent["licenses/fw1.lic"]), {"path", "content"})
        self.assertEqual(base64.b64decode(sent["files/fw1/blob.bin"]["content"]), b"\x00\x01\xff")
        self.assertIn("content_encrypted", str(deploy), "the job row keeps it sealed")
