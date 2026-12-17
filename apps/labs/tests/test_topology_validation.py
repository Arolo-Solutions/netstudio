"""Topology validation: one test per rule: topology, management network and volumes."""

import tempfile
from contextlib import contextmanager
from pathlib import Path

from django.test import TestCase, override_settings

from apps.accounts.roles import Role
from apps.catalog.models import Image
from apps.catalog.tests.images.factories import make_image
from apps.hosts.models import HostImage
from apps.labs.models import Link, NodeConfig, NodeVolume, PortForward
from apps.labs.services.topology import (
    NoFreeInterface,
    interfaces,
    lab_payload,
    next_free_interface,
    parse_payload,
    validate,
)
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.topology_data import (
    SRL_IMAGE,
    link,
    load_images,
    make_templates,
    node,
    payload,
    two_routers,
)

MB = 1024**2


def data_target(data: dict, index: int = 0) -> str:
    """Target of node ``index`` of a payload."""
    return f"node:{data['nodes'][index]['id']}"


class InterfaceTests(TestCase):
    """``interfaces`` and ``next_free_interface``."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with two routers of four interfaces."""
        cls.templates = make_templates()
        cls.lab = make_lab(make_user("alice"), make_host())
        cls.spine = make_node(cls.lab, cls.templates["srl"], "spine1")
        cls.leaf = make_node(cls.lab, cls.templates["srl"], "leaf1")

    def test_interfaces_expand_the_pattern(self) -> None:
        """``if_pattern`` from 1 to ``if_max``."""
        self.assertEqual(interfaces(self.templates["srl"]), ["e1-1", "e1-2", "e1-3", "e1-4"])
        self.assertEqual(interfaces(self.templates["linux"])[-1], "eth8")

    def test_next_free_interface_skips_both_link_ends(self) -> None:
        """An interface used on either end of a link is not free."""
        self.assertEqual(next_free_interface(self.spine), "e1-1")
        Link.objects.create(
            lab=self.lab,
            a_node=self.spine,
            a_interface="e1-1",
            b_node=self.leaf,
            b_interface="e1-2",
        )
        Link.objects.create(
            lab=self.lab,
            a_node=self.leaf,
            a_interface="e1-1",
            b_node=self.spine,
            b_interface="e1-2",
        )
        self.assertEqual(next_free_interface(self.spine), "e1-3")
        self.assertEqual(next_free_interface(self.leaf), "e1-3")

    def test_no_free_interface(self) -> None:
        """All interfaces linked: ``NoFreeInterface``."""
        for number in range(1, 5):
            Link.objects.create(
                lab=self.lab,
                a_node=self.spine,
                a_interface=f"e1-{number}",
                b_node=self.leaf,
                b_interface=f"e1-{number}",
            )
        with self.assertRaises(NoFreeInterface):
            next_free_interface(self.spine)


class ValidationTests(TestCase):
    """``validate``: each rule reports its code on the element it concerns."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A draft lab on a host with 16 GB free and every library image, and the templates."""
        cls.templates = make_templates()
        cls.owner = make_user("alice")
        cls.host = make_host(
            facts={"memory_total_bytes": 16384 * MB, "memory_free_bytes": 16384 * MB}
        )
        load_images(cls.host)
        cls.lab = make_lab(cls.owner, cls.host)

    def check(self, data: dict, lab=None):
        """Validate ``data`` for the lab."""
        return validate(lab or self.lab, parse_payload(data))

    def codes(self, issues, element: str | None = None) -> set[str]:
        """Codes of ``issues``, on ``element`` only when given."""
        return {issue.code for issue in issues if element is None or issue.target == element}

    def assertError(self, data: dict, element: str, code: str, blocking: bool | None = None):
        """``data`` has error ``code`` on ``element`` (and it is blocking or not)."""
        result = self.check(data)
        matches = [i for i in result.errors if i.target == element and i.code == code]
        self.assertTrue(matches, f"{code} on {element} not in {result.as_dict()}")
        if blocking is not None:
            self.assertEqual(matches[0].blocking, blocking)
        return matches[0]

    def test_valid_topology(self) -> None:
        """Two linked routers with library images: no error, no warning."""
        result = self.check(two_routers())
        self.assertTrue(result.ok, result.as_dict())
        self.assertEqual(result.warnings, [])

    def test_answer_format(self) -> None:
        """Issues are ``{target, field, code, message, blocks_start}``."""
        data = two_routers()
        data["nodes"][1]["name"] = "spine1"
        issue = self.check(data).as_dict()["errors"][0]
        self.assertEqual(set(issue), {"target", "field", "code", "message", "blocks_start"})
        self.assertEqual((issue["target"], issue["field"]), ("node:new-1", "name"))

    # Topology errors.

    def test_duplicate_node_name(self) -> None:
        """Two nodes with one name: an error on both."""
        data = two_routers()
        data["nodes"][1]["name"] = "spine1"
        self.assertError(data, "node:new-1", "duplicate_name", blocking=True)
        self.assertError(data, "node:new-2", "duplicate_name")

    def test_invalid_node_name(self) -> None:
        """Letters, digits and - only (containerlab container names)."""
        data = two_routers()
        data["nodes"][0]["name"] = "spine 1"
        self.assertError(data, "node:new-1", "invalid_name", blocking=False)

    def test_node_name_with_a_trailing_newline(self) -> None:
        """``spine1\\n`` is not a name: it would reach the topology file and the downloads."""
        data = two_routers()
        data["nodes"][0]["name"] = "spine1\n"
        self.assertError(data, "node:new-1", "invalid_name", blocking=False)

    def test_empty_node_name(self) -> None:
        """An empty name asks for one, as the volume form does, not for other characters."""
        data = two_routers()
        data["nodes"][0]["name"] = ""
        issue = self.assertError(data, "node:new-1", "name_missing", blocking=False)
        self.assertEqual((issue.field, issue.message), ("name", "Enter a name."))
        codes = self.codes(self.check(data).errors, "node:new-1")
        self.assertNotIn("invalid_name", codes)

    def test_interface_out_of_range(self) -> None:
        """An interface the template does not have (pattern or number above ``if_max``)."""
        data = two_routers()
        data["links"][0]["a_interface"] = "e1-5"
        issue = self.assertError(data, "link:new-3", "interface_out_of_range", blocking=False)
        self.assertEqual(issue.field, "a_interface")
        data["links"][0]["a_interface"] = "eth1"
        self.assertError(data, "link:new-3", "interface_out_of_range")

    def test_interface_used_twice(self) -> None:
        """One interface on two links, across both ends: an error on both links."""
        data = two_routers()
        data["links"].append(link("new-4", "new-2", "e1-2", "new-1", "e1-1"))
        self.assertError(data, "link:new-3", "interface_used_twice", blocking=True)
        issue = self.assertError(data, "link:new-4", "interface_used_twice")
        self.assertEqual(issue.field, "b_interface")

    def test_self_link(self) -> None:
        """A node cannot be linked to itself."""
        data = two_routers()
        data["links"][0]["b_node"] = "new-1"
        data["links"][0]["b_interface"] = "e1-2"
        self.assertError(data, "link:new-3", "self_link", blocking=True)

    def test_link_to_unknown_node(self) -> None:
        """A link end that is not a node of the payload."""
        data = two_routers()
        data["links"][0]["b_node"] = "new-9"
        self.assertError(data, "link:new-3", "unknown_node", blocking=True)

    def test_image_missing_from_library(self) -> None:
        """An image reference that is not a ready live image of the library."""
        data = two_routers()
        data["nodes"][0]["image_reference"] = "unknown.example.com/nokia/srlinux:99.1"
        issue = self.assertError(data, "node:new-1", "image_missing", blocking=False)
        self.assertEqual(issue.field, "image_reference")

    def test_template_without_image(self) -> None:
        """A node of a template shipped without an image says how to get one: upload or pull
        it, then choose it; a lab user is sent to an administrator. It does not block a save."""
        from apps.catalog.models import Template

        Template.objects.filter(slug="srl").update(default_image="")
        data = two_routers()
        data["nodes"][0]["image_reference"] = ""
        admin = make_user("root", Role.ADMINISTRATOR)
        result = validate(self.lab, parse_payload(data), admin)
        issue = next(i for i in result.errors if i.code == "image_none")
        self.assertEqual(
            (issue.target, issue.field, issue.blocking), ("node:new-1", "image_reference", False)
        )
        self.assertEqual(
            issue.message,
            "The template SRL has no image: upload one or pull it from your registry, then"
            " choose it here.",
        )
        self.assertNotIn("image_missing", self.codes(result.errors))
        result = validate(self.lab, parse_payload(data), make_user("bob"))
        issue = next(i for i in result.errors if i.code == "image_none")
        self.assertIn("ask an administrator to upload one or to pull it", issue.message)

    def test_image_of_a_declared_registry_is_pulled_at_start(self) -> None:
        """Not in the library, but its reference names a declared registry: a warning, the start
        pulls it (no click)."""
        data = two_routers()
        data["nodes"][0]["image_reference"] = (
            "registry.arolo-solutions.com/prelude/prelude-te:latest"
        )
        result = self.check(data)
        self.assertNotIn("image_missing", self.codes(result.errors, "node:new-1"))
        self.assertIn("image_pulled_at_start", self.codes(result.warnings, "node:new-1"))

    def test_invalid_env_name(self) -> None:
        """An environment variable name is a shell name: 1BAD never reaches the .clab.yml."""
        data = two_routers()
        data["nodes"][0]["env"] = {"GOOD_1": "x", "1BAD": "x"}
        issue = self.assertError(data, data_target(data), "invalid_env_name", blocking=False)
        self.assertEqual(issue.field, "env")
        self.assertIn("1BAD", issue.message)

    def test_empty_env_name(self) -> None:
        """A studio line ``=value`` comes as an empty name: an error on the field, not lost."""
        data = two_routers()
        data["nodes"][0]["env"] = {"": "empty", "GOOD_VAR": "hello world"}
        issue = self.assertError(data, data_target(data), "invalid_env_name", blocking=False)
        self.assertEqual(issue.field, "env")
        self.assertIn("(no name)", issue.message)

    def test_unknown_template(self) -> None:
        """A template slug that does not exist."""
        data = two_routers()
        data["nodes"][0]["template"] = "nope"
        self.assertError(data, "node:new-1", "unknown_template", blocking=True)

    def test_startup_version_of_another_node(self) -> None:
        """Invalid startup configuration: a saved version of another node."""
        spine = make_node(self.lab, self.templates["srl"], "spine1")
        leaf = make_node(self.lab, self.templates["srl"], "leaf1")
        config = NodeConfig.objects.create(node=leaf, version=1, content="x", sha256="0" * 64)
        data = lab_payload(self.lab)
        spine_data = next(n for n in data["nodes"] if n["id"] == spine.pk)
        spine_data.update(startup_choice="version", startup_version=config.pk)
        self.assertError(data, f"node:{spine.pk}", "invalid_startup_config", blocking=True)
        spine_data["startup_version"] = None
        self.assertError(data, f"node:{spine.pk}", "invalid_startup_config", blocking=False)
        leaf_data = next(n for n in data["nodes"] if n["id"] == leaf.pk)
        leaf_data.update(startup_choice="version", startup_version=config.pk)
        self.assertNotIn(
            "invalid_startup_config", self.codes(self.check(data).errors, f"node:{leaf.pk}")
        )

    def test_invalid_volume_name(self) -> None:
        """Volume names: letters, digits and -."""
        data = payload(
            [
                node(
                    "new-1",
                    "app1",
                    "linux",
                    volumes=[{"id": "new-2", "name": "my data", "path": "/data"}],
                )
            ]
        )
        self.assertError(data, "node:new-1", "invalid_volume_name", blocking=False)

    def test_invalid_volume_path(self) -> None:
        """Mount paths: absolute, normalised, not ``/`` (``/`` cannot be stored)."""
        volume = {"id": "new-2", "name": "data", "path": "data"}
        data = payload([node("new-1", "app1", "linux", volumes=[volume])])
        self.assertError(data, "node:new-1", "invalid_volume_path", blocking=False)
        volume["path"] = "/"
        self.assertError(data, "node:new-1", "invalid_volume_path", blocking=True)

    def test_volume_path_message_says_why(self) -> None:
        """Each refused mount path gets its own reason, not one generic message."""
        cases = {
            "data": "starting with /",
            "/": "/ cannot be a mount path",
            "/a/../b": ". or .. parts",
            "/data/": "remove the / at the end: /data.",
            "/a//b": "//",
            "/my data": "a space, : or ,",
        }
        for path, reason in cases.items():
            with self.subTest(path=path):
                volume = {"id": "new-2", "name": "data", "path": path}
                data = payload([node("new-1", "app1", "linux", volumes=[volume])])
                issue = self.assertError(data, "node:new-1", "invalid_volume_path")
                self.assertIn(reason, issue.message)

    def test_volume_name_used_twice(self) -> None:
        """Two volumes of a node with one name."""
        volumes = [
            {"id": "new-2", "name": "data", "path": "/a"},
            {"id": "new-3", "name": "data", "path": "/b"},
        ]
        data = payload([node("new-1", "app1", "linux", volumes=volumes)])
        issue = self.assertError(data, "node:new-1", "volume_name_used_twice", blocking=True)
        self.assertEqual(issue.field, "volumes.new-3")

    def test_volume_used_twice_is_one_error_on_its_row(self) -> None:
        """One error per name or path used twice, on the later volume, naming the first."""
        volumes = [
            {"id": "new-2", "name": "html", "path": "/usr/share/nginx/html"},
            {"id": "new-3", "name": "html", "path": "/data"},
            {"id": "new-4", "name": "data3", "path": "/usr/share/nginx/html"},
        ]
        data = payload([node("new-1", "app1", "linux", volumes=volumes)])
        errors = [i for i in self.check(data).errors if i.code.startswith("volume_")]
        self.assertEqual(
            [(i.field, i.code) for i in errors],
            [
                ("volumes.new-3", "volume_name_used_twice"),
                ("volumes.new-4", "volume_path_used_twice"),
            ],
        )
        self.assertEqual(len({i.message for i in errors}), 2)
        self.assertIn("/usr/share/nginx/html is already named html", errors[0].message)
        self.assertIn("html is already mounted on /usr/share/nginx/html", errors[1].message)

    def test_volume_path_used_twice(self) -> None:
        """Two volumes of a node on one mount path."""
        volumes = [
            {"id": "new-2", "name": "a", "path": "/data"},
            {"id": "new-3", "name": "b", "path": "/data"},
        ]
        data = payload([node("new-1", "app1", "linux", volumes=volumes)])
        self.assertError(data, "node:new-1", "volume_path_used_twice", blocking=True)

    def test_volumes_only_on_apps(self) -> None:
        """A router with a volume (a validation error)."""
        data = payload([node("new-1", "r1", volumes=[{"id": "new-2", "name": "d", "path": "/d"}])])
        self.assertError(data, "node:new-1", "volume_not_app", blocking=False)

    # Management network.

    def fixed(self, address: str, name: str = "n1", node_id: str = "new-1") -> dict:
        """A router with a fixed management address."""
        return node(node_id, name, mgmt_mode="fixed", mgmt_ipv4=address)

    def test_fixed_address_in_the_lab_subnet(self) -> None:
        """Once allocated, a fixed address must be in the lab subnet."""
        self.lab.mgmt_subnet = "172.20.3.0/24"
        self.lab.save()
        self.assertTrue(self.check(payload([self.fixed("172.20.3.20")])).ok)
        self.assertError(
            payload([self.fixed("172.20.4.20")]), "node:new-1", "mgmt_address_out_of_subnet"
        )
        self.assertError(
            payload([self.fixed("172.20.3.255")]), "node:new-1", "mgmt_address_out_of_subnet"
        )

    def test_fixed_address_before_allocation_is_in_the_pool(self) -> None:
        """No lab subnet yet: the address must be in the host pool (172.20.0.0/16)."""
        self.assertTrue(self.check(payload([self.fixed("172.20.251.11")])).ok)
        issue = self.assertError(
            payload([self.fixed("10.0.0.11")]), "node:new-1", "mgmt_address_out_of_subnet"
        )
        self.assertIn("pool 172.20.0.0/16", issue.message)
        self.assertIn("first start", issue.message)

    def test_fixed_address_before_allocation_in_a_free_block(self) -> None:
        """The first start takes the block of the fixed address: another lab must not hold it."""
        make_lab(self.owner, self.host, "other", mgmt_subnet="172.20.251.0/24")
        issue = self.assertError(
            payload([self.fixed("172.20.251.11")]), "node:new-1", "mgmt_block_taken"
        )
        self.assertIn("lab other", issue.message)
        self.assertTrue(self.check(payload([self.fixed("172.20.252.11")])).ok)

    def test_fixed_addresses_before_allocation_in_one_block(self) -> None:
        """No lab subnet yet: every fixed address must be in the block of the first one by name.

        A lab has one management subnet: two blocks would let the first start
        take a free block that holds neither address.
        """
        data = payload(
            [self.fixed("172.20.10.5", "r2", "new-2"), self.fixed("172.20.9.9", "r1", "new-1")]
        )
        issue = self.assertError(data, "node:new-2", "mgmt_address_other_block", blocking=False)
        self.assertEqual(issue.field, "mgmt_ipv4")
        self.assertIn("same /24 as r1, 172.20.9.0/24", issue.message)
        self.assertNotIn(
            "mgmt_address_other_block", self.codes(self.check(data).errors, "node:new-1")
        )
        same = payload([self.fixed("172.20.9.9", "r1"), self.fixed("172.20.9.10", "r2", "new-2")])
        self.assertTrue(self.check(same).ok, self.check(same).as_dict())

    def test_fixed_address_not_the_gateway(self) -> None:
        """The first address of the subnet is the gateway."""
        self.lab.mgmt_subnet = "172.20.3.0/24"
        self.lab.save()
        self.assertError(payload([self.fixed("172.20.3.1")]), "node:new-1", "mgmt_address_gateway")

    def test_fixed_address_used_twice_names_the_other_node(self) -> None:
        """A fixed address already used by another node is refused, with that node."""
        data = payload([self.fixed("172.20.3.20"), self.fixed("172.20.3.20", "n2", "new-2")])
        issue = self.assertError(data, "node:new-1", "mgmt_address_used_twice", blocking=True)
        self.assertIn("n2", issue.message)

    def test_fixed_address_invalid_or_missing(self) -> None:
        """Not an IPv4 address (cannot be stored), or no address at all."""
        self.assertError(
            payload([self.fixed("172.20.3.300")]), "node:new-1", "invalid_mgmt_address", True
        )
        data = payload([node("new-1", "n1", mgmt_mode="fixed")])
        self.assertError(data, "node:new-1", "mgmt_address_missing", blocking=False)

    def test_auto_address_is_ignored(self) -> None:
        """``mgmt_ipv4`` is ignored unless the mode is fixed."""
        data = payload([node("new-1", "n1", mgmt_ipv4="nonsense")])
        self.assertTrue(self.check(data).ok)

    def test_app_off_mgmt_with_forwards(self) -> None:
        """An app off the management network cannot have port forwards."""
        forward = {"id": "new-2", "node_port": 80, "protocol": "tcp", "host_port": None}
        data = payload([node("new-1", "app1", "linux", mgmt_on=False, forwards=[forward])])
        issue = self.assertError(data, "node:new-1", "forwards_off_mgmt", blocking=False)
        self.assertEqual(issue.field, "mgmt_on")
        data["nodes"][0]["mgmt_on"] = True
        self.assertTrue(self.check(data).ok)

    # Forwards, kept consistent with their storage.

    def test_host_port_out_of_range_or_taken(self) -> None:
        """A chosen host port in the host range, not used by another lab nor twice."""
        other = make_lab(self.owner, self.host, "other")
        PortForward.objects.create(
            lab=other, node=make_node(other, self.templates["srl"]), node_port=22, host_port=20022
        )
        forward = {"id": "new-2", "node_port": 22, "protocol": "tcp", "host_port": 80}
        data = payload([node("new-1", "r1", forwards=[forward])])
        self.assertError(data, "node:new-1", "host_port_out_of_range", blocking=True)
        forward["host_port"] = 20022
        self.assertError(data, "node:new-1", "host_port_taken", blocking=True)
        forward["protocol"] = "udp"
        self.assertTrue(self.check(data).ok)

    def test_forward_used_twice_and_bad_port(self) -> None:
        """One rule per node port and protocol; a node port is 1-65535."""
        forwards = [
            {"id": "new-2", "node_port": 22, "protocol": "tcp", "host_port": None},
            {"id": "new-3", "node_port": 22, "protocol": "tcp", "host_port": None},
        ]
        data = payload([node("new-1", "r1", forwards=forwards)])
        self.assertError(data, "node:new-1", "forward_used_twice", blocking=True)
        codes = [issue.code for issue in self.check(data).errors]
        self.assertEqual(codes.count("forward_used_twice"), 1, "one error per port, not per rule")
        forwards[1]["node_port"] = 70000
        self.assertError(data, "node:new-1", "invalid_forward_port", blocking=True)

    def test_forward_name_too_long(self) -> None:
        """A name over the column size: on that rule's row, naming it and the limit."""
        forward = {"id": "new-2", "node_port": 8080, "protocol": "tcp", "description": "x" * 200}
        data = payload([node("new-1", "r1", forwards=[forward])])
        issue = self.assertError(data, "node:new-1", "too_long", blocking=True)
        self.assertEqual(issue.field, "forwards.new-2")
        self.assertIn("8080/tcp", issue.message)
        self.assertIn("at most 100", issue.message)

    def test_unknown_row_ids(self) -> None:
        """Integer ids must be rows of this lab (a row of another lab is refused)."""
        other = make_lab(self.owner, self.host, "other")
        foreign = make_node(other, self.templates["srl"])
        data = payload([node(foreign.pk, "r1")])
        self.assertError(data, f"node:{foreign.pk}", "unknown_node", blocking=True)

    def test_link_mtu(self) -> None:
        """MTU from 576 to 65535."""
        data = two_routers()
        data["links"][0]["mtu"] = 100
        self.assertError(data, "link:new-3", "invalid_mtu", blocking=True)

    def test_resources(self) -> None:
        """CPU and memory limits above 0."""
        data = two_routers()
        data["nodes"][0]["cpu"] = 0
        data["nodes"][1]["memory_mb"] = 0
        self.assertError(data, "node:new-1", "invalid_cpu", blocking=True)
        self.assertError(data, "node:new-2", "invalid_memory", blocking=True)

    def test_memory_minimum(self) -> None:
        """0.001 GB (1 MB) is not a memory limit: 0.01 to 1024 GB, worded like the CPU."""
        data = two_routers()
        data["nodes"][0]["memory_mb"] = 1
        issue = self.assertError(data, "node:new-1", "invalid_memory", blocking=False)
        self.assertEqual(issue.message, "Enter a memory limit from 0.01 to 1024 GB.")
        data["nodes"][0]["memory_mb"] = 10
        self.assertNotIn("invalid_memory", self.codes(self.check(data).errors))

    # Topology warnings.

    def test_node_without_links(self) -> None:
        """Warning on a node with no link."""
        data = two_routers()
        data["nodes"].append(node("new-9", "lonely"))
        result = self.check(data)
        self.assertTrue(result.ok)
        self.assertEqual(self.codes(result.warnings), {"node_without_links"})
        self.assertEqual(result.warnings[0].target, "node:new-9")

    def test_memory_above_free(self) -> None:
        """Warning on the lab when the memory estimate is above the free memory of the host."""
        data = two_routers()
        self.assertNotIn("memory_above_free", self.codes(self.check(data).warnings))
        data["nodes"][0]["memory_mb"] = 20000
        result = self.check(data)
        self.assertTrue(result.ok)
        self.assertIn("memory_above_free", self.codes(result.warnings, "lab"))

    def test_image_not_on_host(self) -> None:
        """Warning when a library image is not present on the host yet (``HostImage``)."""
        self.assertNotIn("image_not_on_host", self.codes(self.check(two_routers()).warnings))
        rows = HostImage.objects.filter(host=self.host, image__reference=SRL_IMAGE)
        rows.update(present=False)
        with self.archives(SRL_IMAGE):
            result = self.check(two_routers())
        self.assertTrue(result.ok)
        self.assertIn("image_not_on_host", self.codes(result.warnings, "node:new-1"))
        # Only a superseded copy on the host: the live one is transferred at start.
        rows.update(present=True)
        live = make_image("ghcr.io/nokia/srlinux", "25.7.1", status=Image.Status.PULLING)
        Image.objects.live().get(reference=SRL_IMAGE, status=Image.Status.READY).supersede(live)
        with self.archives(SRL_IMAGE):
            self.assertIn("image_not_on_host", self.codes(self.check(two_routers()).warnings))
            # Loaded on another host only: still not on this one.
            HostImage.objects.create(host=make_host("lab-host-2"), image=live, present=True)
            self.assertIn("image_not_on_host", self.codes(self.check(two_routers()).warnings))
            HostImage.objects.create(host=self.host, image=live, present=True)
            self.assertNotIn("image_not_on_host", self.codes(self.check(two_routers()).warnings))

    def test_image_not_on_host_without_archive(self) -> None:
        """A ready copy with no archive is not promised a transfer: the start refuses it."""
        HostImage.objects.filter(host=self.host, image__reference=SRL_IMAGE).update(present=False)
        with self.archives():
            warnings = self.check(two_routers()).warnings
        node_warnings = [w for w in warnings if w.target == "node:new-1"]
        self.assertIn("image_not_sendable", self.codes(warnings, "node:new-1"))
        self.assertNotIn("image_not_on_host", self.codes(warnings, "node:new-1"))
        message = next(w.message for w in node_warnings if w.code == "image_not_sendable")
        self.assertIn("the start will refuse it", message)
        self.assertNotIn("transferred at start", message)
        # A newer version to pull: the start dialog's "Pull the new versions" makes it start.
        Image.objects.live().filter(reference=SRL_IMAGE).update(update_available=True)
        with self.archives():
            warnings = self.check(two_routers()).warnings
        message = next(
            w.message
            for w in warnings
            if w.target == "node:new-1" and w.code == "image_not_sendable"
        )
        self.assertIn("Pull the new versions", message)
        # "Update images at start" on: the start pulls the new version, so it is a transfer,
        # not a refusal; the studio box then says the lab can be started.
        data = two_routers()
        data["lab"] = {**data.get("lab", {}), "update_images_at_start": True}
        with self.archives():
            warnings = [w for w in self.check(data).warnings if w.target == "node:new-1"]
        self.assertEqual(self.codes(warnings), {"image_not_on_host"})
        self.assertIn("the start pulls its new version", warnings[0].message)
        self.assertNotIn("refuse", warnings[0].message)
        # The setting pulls only a newer version: none known, the start still refuses it.
        Image.objects.live().filter(reference=SRL_IMAGE).update(update_available=False)
        with self.archives():
            self.assertIn("image_not_sendable", self.codes(self.check(data).warnings, "node:new-1"))
        # Back on the host: no warning at all.
        HostImage.objects.filter(host=self.host, image__reference=SRL_IMAGE).update(present=True)
        with self.archives():
            codes = self.codes(self.check(two_routers()).warnings)
        self.assertFalse({"image_not_sendable", "image_not_on_host"} & codes)

    def test_image_not_sendable_advice_suits_the_user(self) -> None:
        """The Images page for an administrator, an administrator to ask for anyone else."""
        HostImage.objects.filter(host=self.host, image__reference=SRL_IMAGE).update(present=False)

        def advice(user) -> str:
            with self.archives():
                warnings = validate(self.lab, parse_payload(two_routers()), user).warnings
            return next(w.message for w in warnings if w.code == "image_not_sendable")

        self.assertIn("pull it again from the Images page", advice(None))
        self.assertIn(
            "pull it again from the Images page", advice(make_user("root", Role.ADMINISTRATOR))
        )
        message = advice(make_user("bob"))
        self.assertIn("the start will refuse it (ask an administrator to pull it again)", message)
        self.assertNotIn("Images page", message)

    @contextmanager
    def archives(self, *references: str):
        """Point ``IMAGE_STORE`` at a temporary store holding the archives of ``references``."""
        with tempfile.TemporaryDirectory() as store, override_settings(IMAGE_STORE=store):
            for image in Image.objects.live().filter(reference__in=references):
                image.archive_path = f"{image.pk}.tar"
                image.save(update_fields=["archive_path"])
                (Path(store) / image.archive_path).write_bytes(b"archive")
            yield

    def test_validate_the_stored_topology(self) -> None:
        """Without a payload, ``validate`` checks what is stored."""
        spine = make_node(
            self.lab, self.templates["srl"], "spine1", image_reference="unknown.example.net/nope:1"
        )
        NodeVolume.objects.create(node=spine, name="d", path="/d")
        result = validate(self.lab)
        self.assertEqual(
            self.codes(result.errors, f"node:{spine.pk}"), {"image_missing", "volume_not_app"}
        )
