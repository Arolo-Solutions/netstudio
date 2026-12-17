"""``render_clab_yaml`` golden files and ``parse_clab_yaml`` import.

The golden files are ``apps/labs/tests/golden/<topology>.clab.yml``, one per shared test
topology (``tests/topologies/*.json``). After an intended change of the output, regenerate
them with ``UPDATE_GOLDEN=1 make test app=apps.labs.tests.test_clab`` and review the diff.
"""

import os
from pathlib import Path

import yaml
from django.test import TestCase

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.labs.models import Lab, Link, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services import addressing
from apps.labs.services.clab import (
    import_lab,
    layered_positions,
    parse_clab_yaml,
    render_clab_yaml,
    startup_file_paths,
)
from apps.labs.services.importing import import_topology
from apps.labs.services.topology import TopologyInvalid, lab_payload, save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.topology_data import LINUX_IMAGE, load_topology, make_templates

GOLDEN = Path(__file__).parent / "golden"

#: Management subnet of each test topology when deployed: linux-3 fixes 172.20.251.11.
SUBNETS = {"linux-3": "172.20.251.0/24", "srl-2": "172.20.0.0/24", "forwards": "172.20.1.0/24"}
#: Startup configuration files passed to the generator.
STARTUP_FILES = {"srl-2": {"srl1": "configs/srl1.cfg"}}


def deploy_addresses(lab: Lab, subnet: str) -> None:
    """Give ``lab`` its subnet and every node on the network its address, as a start does."""
    lab.mgmt_subnet = subnet
    lab.save(update_fields=["mgmt_subnet"])
    for node in lab.nodes.filter(mgmt_on=True).order_by("name"):
        addressing.allocate_node_address(lab, node)


class RenderTests(TestCase):
    """The generated file of the three test topologies matches its golden file."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host, an owner and the templates of the test topologies."""
        cls.host = make_host()
        cls.owner = make_user("alice")
        make_templates()

    def load(self, name: str) -> Lab:
        """Save the test topology ``name`` into a new lab and give it its addresses."""
        lab = make_lab(self.owner, self.host, name)
        save_topology(lab, load_topology(name), self.owner, None)
        deploy_addresses(lab, SUBNETS[name])
        # docker_name holds row ids: pin it so that the file does not depend on the database.
        for number, volume in enumerate(lab.volumes.order_by("id"), start=31):
            NodeVolume.objects.filter(pk=volume.pk).update(docker_name=f"netstudio-12-{number}")
        lab.refresh_from_db()
        return lab

    def test_golden_files(self) -> None:
        """linux-3, srl-2 and forwards render as their golden files."""
        for name in ("linux-3", "srl-2", "forwards"):
            with self.subTest(name=name):
                text = render_clab_yaml(self.load(name), STARTUP_FILES.get(name))
                golden = GOLDEN / f"{name}.clab.yml"
                if os.environ.get("UPDATE_GOLDEN"):
                    golden.write_text(text)
                self.assertEqual(text, golden.read_text())

    def test_volumes_by_name_not_binds(self) -> None:
        """Volumes go to the node ``volumes:`` as ``<docker_name>:<path>``."""
        document = yaml.safe_load(render_clab_yaml(self.load("linux-3")))
        n3 = document["topology"]["nodes"]["n3"]
        self.assertEqual(n3["volumes"], ["netstudio-12-31:/data"])
        self.assertNotIn("binds", n3)
        self.assertEqual(n3["network-mode"], "none")
        self.assertNotIn("mgmt-ipv4", n3)

    def test_volume_statuses(self) -> None:
        """``clear_pending`` volumes are written; ``remove_pending`` ones are not."""
        lab = self.load("linux-3")
        n3 = lab.nodes.get(name="n3")
        NodeVolume.objects.filter(node=n3).update(status=NodeVolume.Status.CLEAR_PENDING)
        removed = NodeVolume.objects.create(node=n3, name="old", path="/old")
        NodeVolume.objects.filter(pk=removed.pk).update(status=NodeVolume.Status.REMOVE_PENDING)
        node = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]["n3"]
        self.assertEqual(node["volumes"], ["netstudio-12-31:/data"])

    def test_forward_statuses(self) -> None:
        """``pending_add`` rules are written, ``pending_remove`` ones are not."""
        lab = self.load("forwards")
        PortForward.objects.filter(lab=lab, node_port=22).update(
            status=PortForward.Status.PENDING_REMOVE
        )
        PortForward.objects.filter(lab=lab, node_port=80).update(
            status=PortForward.Status.PENDING_ADD
        )
        web = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]["web"]
        self.assertEqual(web["ports"], ["20001:80/tcp"])

    def test_management_block(self) -> None:
        """One bridge per lab, gateway on the first address, no external access rules (4.5)."""
        mgmt = yaml.safe_load(render_clab_yaml(self.load("srl-2")))["mgmt"]
        self.assertEqual(
            mgmt,
            {
                "network": "lab-srl-2",
                "ipv4-subnet": "172.20.0.0/24",
                "ipv4-gw": "172.20.0.1",
                "external-access": False,
            },
        )

    def test_draft_lab_without_subnet(self) -> None:
        """Before the first start: no subnet, addresses only for fixed nodes."""
        lab = make_lab(self.owner, self.host, "linux-3")
        save_topology(lab, load_topology("linux-3"), self.owner, None)
        document = yaml.safe_load(render_clab_yaml(lab))
        self.assertNotIn("ipv4-subnet", document["mgmt"])
        nodes = document["topology"]["nodes"]
        self.assertEqual(nodes["n1"]["mgmt-ipv4"], "172.20.251.11")
        self.assertNotIn("mgmt-ipv4", nodes["n2"])

    def test_env_and_mtu(self) -> None:
        """Environment variables are sorted and quoted when YAML needs it; mtu is written."""
        lab = self.load("srl-2")
        lab.nodes.filter(name="l1").update(env={"ZONE": "a: b", "DEBUG": "true", "N": "1"})
        lab.links.update(mtu=1500)
        text = render_clab_yaml(lab)
        self.assertIn(
            "      env:\n        DEBUG: 'true'\n        N: '1'\n        ZONE: 'a: b'\n", text
        )
        document = yaml.safe_load(text)
        self.assertEqual(
            document["topology"]["nodes"]["l1"]["env"], {"DEBUG": "true", "N": "1", "ZONE": "a: b"}
        )
        self.assertEqual(document["topology"]["links"][0]["mtu"], 1500)

    def test_fortigate_uuid(self) -> None:
        """A FortiGate gets FORTIGATE_UUID, a UUID5 of its node id: the serial, hence the
        license, survive a redeploy. The node env wins; other kinds get none."""
        import uuid

        lab = self.load("srl-2")
        fortigate = make_template(
            "FortiGate", Template.Category.FIREWALL, Template.Kind.FORTINET_FORTIGATE, "fgt:7.6"
        )
        fgt = make_node(lab, fortigate, "fgt")
        own = make_node(lab, fortigate, "fgt2")
        own.env = {"FORTIGATE_UUID": "11111111-2222-3333-4444-555555555555"}
        own.save()
        nodes = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL, f"netstudio:node:{fgt.pk}"))
        self.assertEqual(nodes["fgt"]["env"], {"FORTIGATE_UUID": expected})
        self.assertEqual(nodes["fgt2"]["env"]["FORTIGATE_UUID"], own.env["FORTIGATE_UUID"])
        self.assertNotIn("env", nodes["l1"])
        again = yaml.safe_load(render_clab_yaml(lab))["topology"]["nodes"]
        self.assertEqual(again["fgt"]["env"]["FORTIGATE_UUID"], expected)

    def test_generic_vm_node(self) -> None:
        """A generic VM: its kind, the limits of the template for the container, no type, no
        startup-config; QEMU_MEMORY and QEMU_SMP of the node env reach vrnetlab as they are."""
        lab = self.load("srl-2")
        ubuntu = make_template(
            "Our Ubuntu VM",
            kind=Template.Kind.GENERIC_VM,
            default_image="vrnetlab/canonical_ubuntu:jammy",
            if_pattern="eth{n}",
        )
        vm1 = make_node(lab, ubuntu, "vm1")
        vm1.env = {"QEMU_MEMORY": "3072", "QEMU_SMP": "2"}
        vm1.save()
        node = yaml.safe_load(render_clab_yaml(lab, startup_file_paths(lab)))["topology"]["nodes"][
            "vm1"
        ]
        self.assertEqual(
            node,
            {
                "kind": "generic_vm",
                "image": "vrnetlab/canonical_ubuntu:jammy",
                "cpu": 2,
                "memory": "4096MB",
                "env": {"QEMU_MEMORY": "3072", "QEMU_SMP": "2"},
            },
        )

    def test_deterministic(self) -> None:
        """Rendering twice gives the same text."""
        lab = self.load("linux-3")
        self.assertEqual(render_clab_yaml(lab), render_clab_yaml(lab))

    def test_empty_lab(self) -> None:
        """A lab without nodes still renders a valid file."""
        lab = make_lab(self.owner, self.host, "empty")
        document = yaml.safe_load(render_clab_yaml(lab))
        self.assertEqual(document["topology"], {"nodes": {}})


class StartupFilePathsTests(TestCase):
    """``startup_file_paths``: the nodes that start with a configuration."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with a router per startup choice and an app."""
        cls.owner = make_user("alice")
        cls.lab = make_lab(cls.owner, make_host())
        templates = make_templates()
        router = templates["srl"]
        defaults = make_template("With default", startup_config="set / system name x\n")

        def add(name: str, template: Template, **fields) -> Node:
            """Add a node of ``template``."""
            return Node.objects.create(
                lab=cls.lab,
                template=template,
                name=name,
                image_reference=template.default_image,
                cpu=1,
                memory_mb=512,
                **fields,
            )

        saved = add("saved", router)
        NodeConfig.objects.create(node=saved, version=1, content="x", sha256="0" * 64)
        add("blank", router)
        add("default", defaults)
        add("template", defaults, startup_choice=Node.StartupChoice.TEMPLATE)
        add("app", templates["linux"])

    def test_paths(self) -> None:
        """Saved versions and non-empty template defaults give a file."""
        self.assertEqual(
            startup_file_paths(self.lab),
            {
                "default": "configs/default.cfg",
                "saved": "configs/saved.cfg",
                "template": "configs/template.cfg",
            },
        )


FILE = """
name: imported
mgmt:
  network: custom
  ipv4-subnet: 172.20.20.0/24
topology:
  kinds:
    nokia_srlinux:
      image: ghcr.io/nokia/srlinux:25.7.1
  nodes:
    spine1:
      kind: nokia_srlinux
      mgmt-ipv4: 172.20.20.11
      startup-config: configs/spine1.cfg
      memory: 2GB
      cpu: 1.5
    grafana:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      binds:
        - grafana-data:/var/lib/grafana
      ports:
        - 3000:3000
        - 127.0.0.1:2055:2055/udp
      env:
        MODE: lab
        DEBUG: true
    probe:
      kind: linux
      network-mode: none
      volumes:
        - probe-data:/data
      exec:
        - ip link set eth1 up
  links:
    - endpoints: ["spine1:e1-1", "grafana:eth1"]
      mtu: 9000
    - endpoints:
        - node: spine1
          interface: e1-2
        - node: probe
          interface: eth1
    - endpoints: ["probe:eth2", "host:probe-eth2"]
"""


class ParseTests(TestCase):
    """``parse_clab_yaml``: kinds to templates, refused kinds, ignored keys."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The router and app templates."""
        cls.templates = make_templates()

    def node(self, result, name: str) -> dict:
        """Return the payload node ``name``."""
        return next(node for node in result.payload["nodes"] if node["name"] == name)

    def test_nodes(self) -> None:
        """Kinds, images, addresses, resources and env are read."""
        result = parse_clab_yaml(FILE)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.name, "imported")
        spine = self.node(result, "spine1")
        self.assertEqual(spine["template"], "srl")
        self.assertEqual(spine["image_reference"], "ghcr.io/nokia/srlinux:25.7.1")
        self.assertEqual((spine["mgmt_mode"], spine["mgmt_ipv4"]), ("fixed", "172.20.20.11"))
        self.assertEqual((spine["cpu"], spine["memory_mb"]), (1.5, 2048))
        grafana = self.node(result, "grafana")
        self.assertEqual(grafana["template"], "linux")
        self.assertEqual(grafana["env"], {"MODE": "lab", "DEBUG": "true"})
        self.assertEqual((grafana["mgmt_mode"], grafana["mgmt_ipv4"]), ("auto", None))
        self.assertEqual(grafana["volumes"], [])
        probe = self.node(result, "probe")
        self.assertFalse(probe["mgmt_on"])
        self.assertEqual(probe["image_reference"], LINUX_IMAGE)
        self.assertEqual((probe["cpu"], probe["memory_mb"]), (1.0, 512))

    def test_ports_become_forwards(self) -> None:
        """``ports:`` become forwards whose host port is allocated."""
        forwards = self.node(parse_clab_yaml(FILE), "grafana")["forwards"]
        self.assertEqual(
            [(f["node_port"], f["protocol"], f["host_port"]) for f in forwards],
            [(3000, "tcp", None), (2055, "udp", None)],
        )

    def test_template_services_become_forwards(self) -> None:
        """The services of the template ticked by default become forwards of an imported node,
        and of a node added in the studio; a service off by default does not."""
        from apps.catalog.models import TemplateService
        from apps.labs.services.topology.payload import new_node

        template = Template.objects.get(slug=self.node(parse_clab_yaml(FILE), "spine1")["template"])
        template.services.all().delete()
        template.port_forwards.all().delete()
        TemplateService.objects.bulk_create(
            [
                TemplateService(template=template, service="ssh", port=22),
                TemplateService(template=template, service="gnmi", port=57400),
                TemplateService(template=template, service="snmp", port=161, protocol="udp"),
                TemplateService(template=template, service="restconf", port=443, default_on=False),
            ]
        )
        forwards = self.node(parse_clab_yaml(FILE), "spine1")["forwards"]
        expected = [(22, "tcp", "SSH"), (161, "udp", "SNMP"), (57400, "tcp", "gNMI")]
        self.assertEqual(
            [(f["node_port"], f["protocol"], f["description"]) for f in forwards], expected
        )
        added = new_node(template)["forwards"]
        self.assertEqual(
            [(f["node_port"], f["protocol"], f["description"]) for f in added], expected
        )

    def test_links(self) -> None:
        """Brief and extended endpoints; links to special endpoints are skipped."""
        result = parse_clab_yaml(FILE)
        ids = {node["name"]: node["id"] for node in result.payload["nodes"]}
        links = [
            (link["a_node"], link["a_interface"], link["b_node"], link["b_interface"], link["mtu"])
            for link in result.payload["links"]
        ]
        self.assertEqual(
            links,
            [
                (ids["spine1"], "e1-1", ids["grafana"], "eth1", 9000),
                (ids["spine1"], "e1-2", ids["probe"], "eth1", None),
            ],
        )

    def test_warnings(self) -> None:
        """``binds:``, ``volumes:``, host ports, startup config and other keys are reported."""
        titles = [notice.title for notice in parse_clab_yaml(FILE).warnings]
        for expected in (
            "Management network not imported",
            "binds: ignored on grafana",
            "volumes: ignored on probe",
            "startup-config: not imported on spine1",
            "ports: host ports not kept on grafana",
            "Link probe:eth2 - host:probe-eth2 ignored",
        ):
            self.assertIn(expected, titles)
        self.assertFalse(any(title.startswith("exec") for title in titles), "exec is kept")
        binds = next(n for n in parse_clab_yaml(FILE).warnings if n.title.startswith("binds"))
        self.assertIn("grafana-data:/var/lib/grafana", binds.detail)

    def test_unknown_kinds_refuse_the_import(self) -> None:
        """Nodes whose kind matches no template refuse the import, named by kind."""
        text = FILE.replace(
            "  links:",
            "    vmx1:\n      kind: juniper_vmx\n    vmx2:\n      kind: juniper_vmx\n"
            "    xrd:\n      kind: cisco_xrd\n  links:\n"
            '    - endpoints: ["vmx1:eth1", "vmx2:eth1"]',
        )
        result = parse_clab_yaml(text)
        self.assertFalse(result.ok)
        self.assertEqual(
            [str(notice) for notice in result.errors],
            [
                "3 nodes cannot be imported: vmx1 and vmx2 use the kind juniper_vmx; xrd uses"
                " the kind cisco_xrd, which match no template on the Templates page. Ask an"
                " administrator to add them, or remove these nodes from the file.",
            ],
        )

    def test_linked_nodes_in_rows(self) -> None:
        """s1 linked to s2 and h1: s1 above, s2 and h1 below it, so no link crosses a node."""
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    s1: {kind: linux}\n    s2: {kind: linux}\n"
            "    h1: {kind: linux}\n    lone: {kind: linux}\n  links:\n"
            '    - endpoints: ["s1:eth1", "s2:eth1"]\n    - endpoints: ["s1:eth2", "h1:eth1"]\n'
        )
        at = {node["name"]: (node["x"], node["y"]) for node in result.payload["nodes"]}
        self.assertEqual(at["s1"], (200.0, 100.0))
        self.assertEqual((at["s2"], at["h1"]), ((100.0, 250.0), (300.0, 250.0)))
        self.assertEqual(at["lone"], (100.0, 400.0))

    def test_layered_positions_side_by_side(self) -> None:
        """Two groups of linked nodes sit side by side, each from its most linked node."""
        positions = layered_positions(
            ["a", "b", "c", "d", "e"], [("a", "b"), ("c", "d"), ("c", "e")]
        )
        self.assertEqual(positions["c"][1], positions["a"][1])
        self.assertLess(positions["c"][0], positions["a"][0])
        self.assertEqual(len(set(positions.values())), 5)

    def test_ring_never_draws_a_link_through_a_node(self) -> None:
        """A ring with a chord (the owner's multivendor lab) goes on a circle: in rows r1-r5
        ran behind r3, which reads as a link that does not exist."""
        from apps.labs.services.clab import _link_through_node

        ids = ["r1", "r2", "r3", "r4", "r5"]
        links = [("r1", "r2"), ("r2", "r3"), ("r3", "r4"), ("r4", "r5"), ("r1", "r5"), ("r2", "r5")]
        positions = layered_positions(ids, links)
        adjacent = {node: [] for node in ids}
        for a, b in links:
            adjacent[a].append(b)
            adjacent[b].append(a)
        self.assertFalse(_link_through_node(positions, adjacent))
        self.assertEqual(len(set(positions.values())), 5)
        self.assertTrue(all(x >= 0 and y >= 0 for x, y in positions.values()))

    def test_kind_aliases(self) -> None:
        """containerlab short kinds (srl, ceos...) match the template of their kind."""
        text = FILE.replace("kind: nokia_srlinux", "kind: srl")
        self.assertEqual(self.node(parse_clab_yaml(text), "spine1")["template"], "nokia-srlinux")

    def test_cisco_vrnetlab_kinds(self) -> None:
        """cisco_n9kv (and its alias vr-n9kv) and cisco_c8000v import with their templates."""
        make_template("Cisco Nexus 9000v", kind=Template.Kind.CISCO_N9KV, if_pattern="eth{n}")
        make_template("Cisco Catalyst 8000V", kind=Template.Kind.CISCO_C8000V, if_pattern="eth{n}")
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    nx: {kind: vr-n9kv}\n    xe: {kind: cisco_c8000v}\n"
            '  links:\n    - endpoints: ["nx:eth1", "xe:eth1"]\n'
        )
        self.assertEqual(result.errors, [])
        self.assertEqual(self.node(result, "nx")["template"], "cisco-nexus-9000v")
        self.assertEqual(self.node(result, "xe")["template"], "cisco-catalyst-8000v")

    def test_routeros_kind_and_aliases(self) -> None:
        """mikrotik_ros and its aliases vr-ros and vr-mikrotik_ros import as RouterOS."""
        make_template(
            "MikroTik RouterOS", kind=Template.Kind.MIKROTIK_ROS, if_pattern="eth{n}", if_max=31
        )
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    r1: {kind: vr-ros}\n"
            "    r2: {kind: vr-mikrotik_ros}\n    r3: {kind: mikrotik_ros}\n"
            '  links:\n    - endpoints: ["r1:eth1", "r2:eth1"]\n'
        )
        self.assertEqual(result.errors, [])
        for name in ("r1", "r2", "r3"):
            with self.subTest(name=name):
                self.assertEqual(self.node(result, name)["template"], "mikrotik-routeros")

    def test_generic_vm_kind(self) -> None:
        """generic_vm imports with its template, eth1 and up as written."""
        make_template("Ubuntu VM", kind=Template.Kind.GENERIC_VM, if_pattern="eth{n}", if_max=16)
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    vm1: {kind: generic_vm}\n"
            "    vm2: {kind: generic_vm}\n"
            '  links:\n    - endpoints: ["vm1:eth1", "vm2:eth2"]\n'
        )
        self.assertEqual(result.errors, [])
        for name in ("vm1", "vm2"):
            with self.subTest(name=name):
                self.assertEqual(self.node(result, name)["template"], "ubuntu-vm")

    def test_volume_advice_fits_the_node(self) -> None:
        """Only apps get the "add it as a volume" advice."""
        text = FILE.replace(
            "  links:", "    r9:\n      kind: nokia_srlinux\n      binds: [/tmp/x:/x]\n  links:", 1
        )
        warnings = {n.title: n.detail for n in parse_clab_yaml(text).warnings}
        self.assertIn("Only apps have volumes", warnings["binds: ignored on r9"])
        self.assertIn("Add it as a volume", warnings["binds: ignored on grafana"])

    def test_string_mount_is_one_mount(self) -> None:
        """``binds: /a:/b`` (a string, not a list) is named whole, not letter by letter."""
        text = FILE.replace(
            "  links:", "    r9:\n      kind: nokia_srlinux\n      binds: /tmp/x:/x\n  links:", 1
        )
        warnings = {n.title: n.detail for n in parse_clab_yaml(text).warnings}
        self.assertIn("r9 mounts /tmp/x:/x. ", warnings["binds: ignored on r9"])

    def test_disabled_template_is_unknown(self) -> None:
        """A disabled template does not import its kind."""
        Template.objects.filter(kind=Template.Kind.NOKIA_SRLINUX).update(enabled=False)
        self.assertIn("nokia_srlinux", str(parse_clab_yaml(FILE).errors[0]))

    def test_template_by_image(self) -> None:
        """Among templates of one kind, the one that allows the image wins."""
        text = FILE.replace("ghcr.io/nokia/srlinux:25.7.1", "ghcr.io/nokia/srlinux:25.10.5")
        self.assertEqual(self.node(parse_clab_yaml(text), "spine1")["template"], "nokia-srlinux")

    def test_bad_files(self) -> None:
        """Not YAML, not a mapping, no nodes, a node without kind, a link to a missing node."""
        cases = {
            "name: [": "The file is not valid YAML",
            "- a\n- b\n": "The file is not a containerlab topology",
            "name: x\ntopology: {}\n": "The file has no nodes",
            "name: x\ntopology:\n  nodes:\n    a: {}\n": "Node a has no kind",
            "name: x\ntopology:\n  nodes:\n    a: {kind: linux}\n  links:\n"
            '    - endpoints: ["a:eth1", "b:eth1"]\n': "A link names the node b",
            "name: x\ntopology:\n  nodes:\n    a: {kind: linux}\n  links:\n"
            '    - endpoints: ["a:eth1"]\n': "A link does not have two endpoints",
        }
        for text, title in cases.items():
            with self.subTest(title=title):
                result = parse_clab_yaml(text)
                self.assertFalse(result.ok)
                self.assertEqual(result.errors[0].title, title)

    def test_no_name_is_not_an_error(self) -> None:
        """A file without ``name:`` parses: the import dialog names the lab."""
        result = parse_clab_yaml("topology:\n  nodes:\n    a: {kind: linux}\n")
        self.assertTrue(result.ok)
        self.assertEqual(result.name, "")

    def test_bad_values_fall_back_to_the_template(self) -> None:
        """A memory or cpu that cannot be read keeps the template default, with a warning."""
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    a: {kind: linux, memory: lots, cpu: -1}\n"
        )
        node = result.payload["nodes"][0]
        self.assertEqual((node["cpu"], node["memory_mb"]), (1.0, 512))
        self.assertEqual(
            [notice.title for notice in result.warnings],
            ["cpu: ignored on a", "memory: ignored on a"],
        )


def vendor_file(nodes: str, *links: tuple[str, str]) -> str:
    """A ``.clab.yml`` with ``nodes`` (YAML lines under ``nodes:``) and ``links``."""
    endpoints = "".join(f'    - endpoints: ["{a_side}", "{b_side}"]\n' for a_side, b_side in links)
    return f"name: vendor\ntopology:\n  nodes:\n{nodes}  links:\n{endpoints}"


class VendorInterfaceTests(TestCase):
    """Vendor names of the data ports of a VM kind (``ether2``, ``port2``, ``Gi2``) become the
    template names containerlab maps them to."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The router and app templates, RouterOS, FortiGate and C8000V on eth{n}."""
        cls.host = make_host()
        cls.owner = make_user("alice")
        make_templates()
        make_template(
            "MikroTik RouterOS", kind=Template.Kind.MIKROTIK_ROS, if_pattern="eth{n}", if_max=31
        )
        make_template(
            "FortiGate",
            category=Template.Category.FIREWALL,
            kind=Template.Kind.FORTINET_FORTIGATE,
            if_pattern="eth{n}",
            if_max=12,
        )
        make_template(
            "Cisco Catalyst 8000V", kind=Template.Kind.CISCO_C8000V, if_pattern="eth{n}", if_max=9
        )

    def links(self, result) -> list[tuple[str, str]]:
        """Return the interfaces of each payload link, by node name."""
        names = {node["id"]: node["name"] for node in result.payload["nodes"]}
        return [
            (
                f"{names[link['a_node']]}:{link['a_interface']}",
                f"{names[link['b_node']]}:{link['b_interface']}",
            )
            for link in result.payload["links"]
        ]

    def warning(self, result, start: str):
        """Return the import warning whose title starts with ``start``, or None."""
        return next((notice for notice in result.warnings if notice.title.startswith(start)), None)

    def test_routeros_and_its_aliases(self) -> None:
        """ether2 is the first data port (eth1), ether5 the fourth; both ends translated."""
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: vr-ros}\n    r2: {kind: vr-mikrotik_ros}\n"
                "    r3: {kind: mikrotik_ros}\n",
                ("r1:ether2", "r2:ether2"),
                ("r1:ether5", "r3:ether3"),
            )
        )
        self.assertEqual(result.errors, [])
        self.assertEqual(self.links(result), [("r1:eth1", "r2:eth1"), ("r1:eth4", "r3:eth2")])
        notice = self.warning(result, "links: interface names translated")
        self.assertEqual(notice.title, "links: interface names translated on r1, r2 and r3")
        self.assertEqual(
            notice.detail,
            "r1: ether2 imported as eth1, ether5 imported as eth4. r2: ether2 imported as eth1."
            " r3: ether3 imported as eth2. containerlab connects both names to the same data"
            " port.",
        )

    def test_fortigate_and_c8000v(self) -> None:
        """port2 and Gi2 / GigabitEthernet3 (with or without a space) are the data ports."""
        result = parse_clab_yaml(
            vendor_file(
                "    fw1: {kind: fortinet_fortigate}\n    xe1: {kind: cisco_c8000v}\n",
                ("fw1:port2", "xe1:Gi2"),
                ("fw1:port4", "xe1:GigabitEthernet3"),
                ("fw1:port12", "xe1:GigabitEthernet 4"),
            )
        )
        self.assertEqual(
            self.links(result),
            [("fw1:eth1", "xe1:eth1"), ("fw1:eth3", "xe1:eth2"), ("fw1:eth11", "xe1:eth3")],
        )

    def errors(self, result, name: str) -> list[str]:
        """Import ``result`` as lab ``name``; return the messages of its validation errors."""
        saved = import_lab(result, Lab(name=name, host=self.host), self.owner)
        return [issue.message for issue in saved.validation.errors]

    def test_mapped_as_containerlab_does(self) -> None:
        """port02 and aport4 are port 2 and port 4 for containerlab: eth1 and eth3."""
        result = parse_clab_yaml(
            vendor_file(
                "    fw1: {kind: fortinet_fortigate}\n    fw2: {kind: fortinet_fortigate}\n",
                ("fw1:port02", "fw2:aport4"),
            )
        )
        self.assertEqual(self.links(result), [("fw1:eth1", "fw2:eth3")])

    def test_c8000v_network_mode_none(self) -> None:
        """NetStudio keeps the C8000V on the management network whatever the file says (node,
        kind or defaults): Gi1 stays the management port, Gi2 is eth1."""
        node_level = vendor_file(
            "    xe1: {kind: cisco_c8000v, network-mode: none}\n    xe2: {kind: cisco_c8000v}\n",
            ("xe1:Gi1", "xe2:Gi2"),
        )
        kind_level = node_level.replace(", network-mode: none", "").replace(
            "topology:\n", "topology:\n  kinds:\n    cisco_c8000v: {network-mode: none}\n"
        )
        defaults_level = node_level.replace(", network-mode: none", "").replace(
            "topology:\n", "topology:\n  defaults: {network-mode: none}\n"
        )
        for level, text in (
            ("node", node_level),
            ("kind", kind_level),
            ("defaults", defaults_level),
        ):
            with self.subTest(level=level):
                result = parse_clab_yaml(text)
                self.assertEqual(self.links(result), [("xe1:Gi1", "xe2:eth1")])
                notice = self.warning(result, "links: management port used")
                self.assertEqual(notice.title, "links: management port used on xe1")

    def test_names_left_as_written(self) -> None:
        """A name of the template, a kind outside the table, a name the pattern does not match
        (case and anchoring as containerlab), a name ending like eth<n> (containerlab keeps
        it): not translated, no warning."""
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: mikrotik_ros}\n    s1: {kind: nokia_srlinux}\n"
                "    fw1: {kind: fortinet_fortigate}\n    r2: {kind: mikrotik_ros}\n",
                ("r1:eth3", "s1:ether2"),
                ("r1:Ether4", "fw1:port2x"),
                ("r2:ether2eth9", "fw1:eth5"),
            )
        )
        self.assertEqual(
            self.links(result),
            [("r1:eth3", "s1:ether2"), ("r1:Ether4", "fw1:port2x"), ("r2:ether2eth9", "fw1:eth5")],
        )
        self.assertIsNone(self.warning(result, "links:"))

    def test_template_named_after_the_vendor(self) -> None:
        """A FortiGate template on port1 to port10 keeps port2; port11, port02 and aport4 are
        left as written, with no translation, and the validation names them."""
        Template.objects.filter(kind=Template.Kind.FORTINET_FORTIGATE).update(
            if_pattern="port{n}", if_max=10
        )
        result = parse_clab_yaml(
            vendor_file(
                "    fw1: {kind: fortinet_fortigate}\n    fw2: {kind: fortinet_fortigate}\n",
                ("fw1:port2", "fw2:port11"),
                ("fw1:port02", "fw2:aport4"),
            )
        )
        self.assertEqual(
            self.links(result), [("fw1:port2", "fw2:port11"), ("fw1:port02", "fw2:aport4")]
        )
        self.assertIsNone(self.warning(result, "links:"))
        errors = self.errors(result, "fortigate")
        for message in (
            "fw2 has no interface port11 (port1 to port10).",
            "fw1 has no interface port02 (port1 to port10).",
            "fw2 has no interface aport4 (port1 to port10).",
        ):
            self.assertIn(message, errors)

    def test_port_beyond_the_template(self) -> None:
        """ether40 would be eth39, past the 31 interfaces: kept, the validation names it."""
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: mikrotik_ros}\n    r2: {kind: mikrotik_ros}\n",
                ("r1:ether40", "r2:ether2"),
            )
        )
        self.assertEqual(self.links(result), [("r1:ether40", "r2:eth1")])
        self.assertIn("r1 has no interface ether40 (eth1 to eth31).", self.errors(result, "far"))

    def test_management_port(self) -> None:
        """ether1 is not translated: the import says why, the studio names the interface.
        ether0 is no port at all: the validation alone reports it."""
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: mikrotik_ros}\n    r2: {kind: mikrotik_ros}\n",
                ("r1:ether1", "r2:ether2"),
                ("r1:ether3", "r2:ether0"),
            )
        )
        self.assertEqual(self.links(result), [("r1:ether1", "r2:eth1"), ("r1:eth2", "r2:ether0")])
        notice = self.warning(result, "links: management port used")
        self.assertEqual(notice.title, "links: management port used on r1")
        self.assertEqual(
            notice.detail,
            "r1: ether1 is the management port of a mikrotik_ros node, containerlab refuses a"
            " link on it. Move the link to a data interface in the studio.",
        )
        errors = self.errors(result, "mgmt")
        self.assertIn("r1 has no interface ether1 (eth1 to eth31).", errors)
        self.assertIn("r2 has no interface ether0 (eth1 to eth31).", errors)

    def test_dict_endpoints(self) -> None:
        """Only an interface written as text is translated: the text of a list or a mapping
        holding ether2 stays as the import writes it, an integer stays "2"."""
        result = parse_clab_yaml(
            "name: dicts\ntopology:\n  nodes:\n"
            "    r1: {kind: mikrotik_ros}\n    r2: {kind: mikrotik_ros}\n"
            "    r3: {kind: mikrotik_ros}\n    r4: {kind: mikrotik_ros}\n"
            "  links:\n"
            "    - endpoints: [{node: r1, interface: [ether2]},\n"
            "                  {node: r2, interface: {a: ether3}}]\n"
            "    - endpoints: [{node: r3, interface: ether2}, {node: r4, interface: 2}]\n"
        )
        self.assertEqual(
            self.links(result),
            [("r1:['ether2']", "r2:{'a': 'ether3'}"), ("r3:eth1", "r4:2")],
        )
        notice = self.warning(result, "links: interface names translated")
        self.assertEqual(notice.title, "links: interface names translated on r3")
        errors = self.errors(result, "dicts")
        self.assertIn("r1 has no interface ['ether2'] (eth1 to eth31).", errors)
        self.assertIn("r2 has no interface {'a': 'ether3'} (eth1 to eth31).", errors)

    def test_long_names_left_to_the_validation(self) -> None:
        """A name over the column limit is neither searched nor converted (Python refuses to
        convert a string of more than 4300 digits to an int): kept as written, the import
        refused as for any long name. A long number within the limit is kept without error."""
        huge = "ether" + "9" * 5000
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: mikrotik_ros}\n    r2: {kind: mikrotik_ros}\n",
                (f"r1:{huge}", "r2:ether2"),
            )
        )
        self.assertEqual(self.links(result), [(f"r1:{huge}", "r2:eth1")])
        with self.assertRaises(TopologyInvalid) as refused:
            import_lab(result, Lab(name="long", host=self.host), self.owner)
        self.assertIn(
            "Interface name too long.",
            [issue.message for issue in refused.exception.result.blocking],
        )
        long_number = "ether" + "1" * 30
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: mikrotik_ros}\n    r2: {kind: mikrotik_ros}\n",
                (f"r1:{long_number}", "r2:ether2"),
            )
        )
        self.assertEqual(self.links(result), [(f"r1:{long_number}", "r2:eth1")])

    def test_c8000v_whitespace_as_go(self) -> None:
        """Go's \\s has no vertical tab: Gi<VT>8 is kept; a tab or a space still maps."""
        result = parse_clab_yaml(
            vendor_file(
                "    xe1: {kind: cisco_c8000v}\n    xe2: {kind: cisco_c8000v}\n",
                # YAML escapes: a raw vertical tab is not allowed in a YAML stream.
                ("xe1:Gi\\v8", "xe2:Gi\\t7"),
                ("xe1:Gi 2", "xe2:Gi3"),
            )
        )
        self.assertEqual(self.links(result), [("xe1:Gi\v8", "xe2:eth6"), ("xe1:eth1", "xe2:eth2")])

    def test_management_port_spellings(self) -> None:
        """Two spellings of the management port on one node, one of them on two links: one
        sentence, each spelling once."""
        result = parse_clab_yaml(
            vendor_file(
                "    xe1: {kind: cisco_c8000v}\n    xe2: {kind: cisco_c8000v}\n",
                ("xe1:Gi1", "xe2:Gi2"),
                ("xe1:GigabitEthernet1", "xe2:Gi3"),
                ("xe1:Gi1", "xe2:Gi4"),
            )
        )
        self.assertEqual(
            self.warning(result, "links: management port used").detail,
            "xe1: Gi1 and GigabitEthernet1 name the management port of a cisco_c8000v node,"
            " containerlab refuses a link on it. Move the link to a data interface in the"
            " studio.",
        )

    def test_imported_lab_is_valid_and_renders_template_names(self) -> None:
        """The links pass the validation and the generated file names eth<n>."""
        result = parse_clab_yaml(
            vendor_file(
                "    r1: {kind: mikrotik_ros}\n    fw1: {kind: fortinet_fortigate}\n"
                "    xe1: {kind: cisco_c8000v}\n",
                ("r1:ether2", "fw1:port2"),
                ("fw1:port3", "xe1:GigabitEthernet2"),
            )
        )
        lab = Lab(name="vendor", host=self.host)
        saved = import_lab(result, lab, self.owner)
        self.assertEqual(
            [issue.code for issue in saved.validation.errors if issue.target.startswith("link")],
            [],
        )
        text = render_clab_yaml(lab)
        self.assertIn('["r1:eth1", "fw1:eth1"]', text)
        self.assertIn('["fw1:eth2", "xe1:eth1"]', text)


class ImportTests(TestCase):
    """``import_lab`` and the round trip render, import, render (M4 acceptance)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two hosts with the same resources, an owner, the templates."""
        cls.host = make_host()
        cls.other_host = make_host("lab-host-2")
        cls.owner = make_user("alice")
        make_templates()

    def test_import_creates_a_draft_lab(self) -> None:
        """The lab is a draft owned by the user, with the nodes, links and forwards.

        The router gets the default forward of its template (22/tcp), as in the studio.
        """
        result = parse_clab_yaml(FILE)
        lab = Lab(name=result.name, host=self.host)
        saved = import_lab(result, lab, self.owner)
        self.assertEqual((lab.state, lab.owner, lab.topology_version), ("draft", self.owner, 1))
        self.assertEqual(lab.nodes.count(), 3)
        self.assertEqual(Link.objects.filter(lab=lab).count(), 2)
        self.assertEqual(
            sorted(lab.port_forwards.values_list("host_port", "node_port", "protocol")),
            [(20000, 22, "tcp"), (20000, 2055, "udp"), (20001, 3000, "tcp")],
        )
        self.assertEqual(lab.port_forwards.get(node_port=22).node.name, "spine1")
        self.assertFalse(NodeVolume.objects.filter(lab=lab).exists())
        self.assertEqual(saved.validation.blocking, [])

    def test_blocking_error_creates_nothing(self) -> None:
        """A topology the database cannot store refuses the import, and no lab is left."""
        result = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n"
            "    a: {kind: linux, mgmt-ipv4: 172.20.0.11}\n"
            "    b: {kind: linux, mgmt-ipv4: 172.20.0.11}\n"
        )
        with self.assertRaises(TopologyInvalid):
            import_lab(result, Lab(name=result.name, host=self.host), self.owner)
        self.assertFalse(Lab.objects.filter(name="x").exists())

    def test_round_trip(self) -> None:
        """Render a lab, import the file on another host, render it again: same file."""
        source = make_lab(self.owner, self.host, "fabric")
        save_topology(source, load_topology("forwards"), self.owner, None)
        deploy_addresses(source, "172.20.0.0/24")
        text = render_clab_yaml(source)
        result = parse_clab_yaml(text)
        self.assertEqual(result.errors, [])
        copy = Lab(name=result.name, host=self.other_host)
        import_lab(result, copy, self.owner)
        deploy_addresses(copy, "172.20.0.0/24")
        self.assertEqual(render_clab_yaml(copy), text)

    def test_round_trip_of_every_test_topology(self) -> None:
        """Each test topology survives render then import, volumes aside.

        The import adds the default forwards of the templates the file does not have.
        """
        for name in ("linux-3", "srl-2", "forwards"):
            with self.subTest(name=name):
                source = make_lab(self.owner, self.host, f"src-{name}")
                save_topology(source, load_topology(name), self.owner, None)
                result = parse_clab_yaml(render_clab_yaml(source))
                self.assertEqual(result.errors, [])
                copy = Lab(name=f"copy-{name}", host=self.other_host)
                import_lab(result, copy, self.owner)
                self.assertEqual(
                    sorted(copy.nodes.values_list("name", "template__slug", "mgmt_on")),
                    sorted(source.nodes.values_list("name", "template__slug", "mgmt_on")),
                )
                self.assertEqual(copy.links.count(), source.links.count())
                rule = ("node__name", "node_port", "protocol")
                expected = set(source.port_forwards.values_list(*rule)) | {
                    (node.name, default.port, default.protocol)
                    for node in source.nodes.select_related("template")
                    if node.mgmt_on
                    for default in node.template.port_forwards.all()
                }
                self.assertEqual(set(copy.port_forwards.values_list(*rule)), expected)
                self.assertFalse(copy.volumes.exists())


class ExecTests(TestCase):
    """``exec`` as a node property: payload, render, duplicate payload."""

    def test_payload_render_and_round_trip(self) -> None:
        """Saved from the payload, rendered as exec:, read back by the import."""
        make_templates()
        owner = make_user("alice")
        lab = make_lab(owner, make_host(), "execs")
        payload = parse_clab_yaml(
            "name: execs\ntopology:\n  nodes:\n    r1:\n      kind: nokia_srlinux\n"
            "      exec: [echo one, 'echo two']\n"
        ).payload
        save_topology(lab, payload, owner, None)
        node = lab.nodes.get()
        self.assertEqual(node.exec, ["echo one", "echo two"])
        self.assertEqual(lab_payload(lab)["nodes"][0]["exec"], ["echo one", "echo two"])
        document = yaml.safe_load(render_clab_yaml(lab))
        self.assertEqual(document["topology"]["nodes"]["r1"]["exec"], ["echo one", "echo two"])
        again = parse_clab_yaml(render_clab_yaml(lab))
        self.assertEqual(again.payload["nodes"][0]["exec"], ["echo one", "echo two"])

    def test_validation(self) -> None:
        """An empty command is an error on the exec field; the commands may come as lines."""
        make_templates()
        owner = make_user("bob")
        lab = make_lab(owner, make_host(), "execs")
        payload = parse_clab_yaml(
            "name: x\ntopology:\n  nodes:\n    r1: {kind: nokia_srlinux}\n"
        ).payload
        payload["nodes"][0]["exec"] = ["echo ok", "  "]
        saved = save_topology(lab, payload, owner, None)
        self.assertIn("exec", [issue.field for issue in saved.validation.errors])
        # The commands typed in the studio, one per line, are read by the server.
        payload["nodes"][0]["exec"] = " echo one \n\n echo two"
        payload["expected_version"] = None
        other = make_lab(owner, lab.host, "other")
        save_topology(other, payload, owner, None)
        self.assertEqual(other.nodes.get().exec, ["echo one", "echo two"])


PORTS_FILE = """
name: ports
topology:
  nodes:
    collector1:
      kind: linux
      image: ghcr.io/srl-labs/network-multitool:latest
      ports:
{ports}
"""


class HostPortTests(TestCase):
    """``ports:`` keep their host port when it is free on the host."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A host with the range 20000-29999, an owner, the templates."""
        make_templates()
        cls.host = make_host()
        cls.owner = make_user("alice")

    def parse(self, *ports: str, host=True):
        """Parse a file whose node ``collector1`` has ``ports``."""
        text = PORTS_FILE.format(ports="\n".join(f'        - "{port}"' for port in ports))
        return parse_clab_yaml(text, host=self.host if host else None)

    def forwards(self, result) -> list[tuple]:
        """Return (node port, protocol, host port) of the rules of collector1."""
        node = next(n for n in result.payload["nodes"] if n["name"] == "collector1")
        return [(f["node_port"], f["protocol"], f["host_port"]) for f in node["forwards"]]

    def titles(self, result) -> list[str]:
        """Return the titles of the warnings."""
        return [notice.title for notice in result.warnings]

    def test_kept(self) -> None:
        """A port of the range, free: kept, with a note and no warning."""
        result = self.parse("20013:4030/tcp")
        self.assertEqual(self.forwards(result)[0], (4030, "tcp", 20013))
        self.assertEqual(result.notes, ["host ports kept on collector1 (20013)"])
        self.assertFalse(any("host ports" in title for title in self.titles(result)))

    def test_forms(self) -> None:
        """No protocol is tcp, a listen address is dropped with a warning, udp is kept."""
        result = self.parse("20013:4030", "127.0.0.1:20014:4031", "20015:4032/udp")
        self.assertEqual(
            self.forwards(result)[:3],
            [(4030, "tcp", 20013), (4031, "tcp", 20014), (4032, "udp", 20015)],
        )
        self.assertIn("ports: listen address 127.0.0.1 ignored on collector1", self.titles(result))
        self.assertEqual(result.notes, ["host ports kept on collector1 (20013, 20014, 20015/udp)"])

    def test_container_port_alone(self) -> None:
        """No host port: automatic, and nothing to report."""
        result = self.parse("4030")
        self.assertEqual(self.forwards(result)[0], (4030, "tcp", None))
        self.assertEqual(result.notes, [])
        self.assertFalse(any("host ports" in title for title in self.titles(result)))

    def test_range_is_ignored(self) -> None:
        """A range of ports is not a single port: ignored with a warning, as before."""
        result = self.parse("8000-8010:8000-8010")
        self.assertEqual(self.forwards(result), [])
        self.assertIn("ports: 8000-8010:8000-8010 ignored on collector1", self.titles(result))

    def test_out_of_range(self) -> None:
        """A port outside the range of the host is changed, with the exact reason."""
        result = self.parse("8443:4030/tcp")
        self.assertEqual(self.forwards(result)[0], (4030, "tcp", None))
        warning = next(n for n in result.warnings if "host ports" in n.title)
        self.assertEqual(warning.title, "ports: host ports not kept on collector1")
        self.assertEqual(
            warning.detail,
            "collector1: host port 8443/tcp (to port 4030) is outside the range 20000-29999"
            " of the host; NetStudio picks another.",
        )
        self.assertEqual(result.notes, [])

    def test_used_by_another_lab(self) -> None:
        """A port a rule of the host uses (pending removal too) is changed, the lab is named."""
        other = make_lab(self.owner, self.host, "other")
        node = make_node(other, Template.objects.first(), "n1")
        for port, status in ((20013, "deployed"), (20014, "pending_remove")):
            PortForward.objects.create(
                lab=other, node=node, node_port=22, host_port=port, status=status
            )
        # The same port in udp is another rule: free.
        result = self.parse("20013:4030", "20014:4031", "20013:4032/udp")
        self.assertEqual(
            self.forwards(result)[:3],
            [(4030, "tcp", None), (4031, "tcp", None), (4032, "udp", 20013)],
        )
        warning = next(n for n in result.warnings if "host ports" in n.title)
        self.assertIn("20013/tcp (to port 4030) is already used by the lab other", warning.detail)
        self.assertIn("20014/tcp (to port 4031) is already used by the lab other", warning.detail)

    def test_other_host_is_free(self) -> None:
        """A rule of another host does not count."""
        other_host = make_host("lab-host-2")
        other = make_lab(self.owner, other_host, "other")
        node = make_node(other, Template.objects.first(), "n1")
        PortForward.objects.create(lab=other, node=node, node_port=22, host_port=20013)
        self.assertEqual(self.forwards(self.parse("20013:4030"))[0], (4030, "tcp", 20013))

    def test_duplicate_in_the_file(self) -> None:
        """The second use of a host port in the file is changed."""
        result = self.parse("20013:4030", "20013:4031")
        self.assertEqual(self.forwards(result)[:2], [(4030, "tcp", 20013), (4031, "tcp", None)])
        warning = next(n for n in result.warnings if "host ports" in n.title)
        self.assertIn("20013/tcp (to port 4031) is duplicated in the file", warning.detail)

    def test_no_host(self) -> None:
        """Without a host nothing is kept and the old warning stays."""
        result = self.parse("20013:4030", host=False)
        self.assertEqual(self.forwards(result)[0], (4030, "tcp", None))
        self.assertIn("ports: host ports not kept on collector1", self.titles(result))

    def test_import_creates_the_forward_on_the_port(self) -> None:
        """The imported lab has a rule on 20013 and a note for the dialog."""
        text = PORTS_FILE.format(ports='        - "20013:4030/tcp"\n        - "8443:4031"')
        outcome = import_topology(text, None, name="", host=self.host, owner=self.owner)
        self.assertIsNotNone(outcome.lab, outcome.errors)
        rules = {rule.node_port: rule.host_port for rule in outcome.lab.port_forwards.all()}
        self.assertEqual(rules[4030], 20013)
        self.assertIn(rules[4031], range(20000, 30000))
        self.assertNotEqual(rules[4031], 20013)
        self.assertIn("host ports kept on collector1 (20013)", outcome.notes)
        self.assertIn("ports: host ports not kept on collector1", outcome.notes)
