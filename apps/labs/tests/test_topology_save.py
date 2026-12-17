"""``save_topology`` and the studio payload."""

from django.test import TestCase
from django.utils import timezone

from apps.hosts.models import Host
from apps.labs.models import Lab, Link, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services.topology import (
    PayloadError,
    TopologyConflict,
    TopologyInvalid,
    TopologyReadOnly,
    lab_payload,
    parse_payload,
    save_topology,
    validate,
)
from apps.labs.services.topology.validation import Issue, ValidationResult
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import (
    load_topology,
    make_templates,
    node,
    payload,
    two_routers,
)


def forward(forward_id, node_port: int, host_port: int | None = None, protocol: str = "tcp"):
    """Return a payload forward rule."""
    return {
        "id": forward_id,
        "node_port": node_port,
        "protocol": protocol,
        "host_port": host_port,
        "description": "",
    }


class PayloadTests(TestCase):
    """``parse_payload`` checks the shape; ``lab_payload`` gives the stored topology back."""

    def test_wrong_shapes(self) -> None:
        """A wrong shape or type raises ``PayloadError`` (HTTP 400 for the API)."""
        cases = [
            [],
            {"nodes": {}},
            {"nodes": [{"id": 0, "name": "a", "template": "srl", "cpu": 1, "memory_mb": 1}]},
            {"nodes": [{"id": "x1", "name": "a", "template": "srl", "cpu": 1, "memory_mb": 1}]},
            {"nodes": [node("new-1", "a", mgmt_mode="dhcp")]},
            {"nodes": [node("new-1", "a"), node("new-1", "b")]},
            {"nodes": [node("new-1", "a", forwards=[forward("new-1", 22)])]},
            {"links": [{"id": "new-1", "a_node": "new-2"}]},
            {"lab": {"mgmt_outbound": "yes"}},
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(PayloadError):
                parse_payload(case)

    def test_same_integer_id_on_two_kinds(self) -> None:
        """Row ids are unique per kind: node 7 and forward 7 can coexist."""
        data = payload([node(7, "a", forwards=[forward(7, 22)])])
        self.assertEqual(parse_payload(data).nodes[0].forwards[0].id, 7)

    def test_shared_test_topologies_parse(self) -> None:
        """``tests/topologies/*.json`` are payloads."""
        for name in ("linux-3", "srl-2", "forwards"):
            with self.subTest(name=name):
                topology = parse_payload(load_topology(name))
                self.assertIsNone(topology.expected_version)
                self.assertTrue(topology.nodes)


class SaveTests(TestCase):
    """Saving a draft lab: rows matched by id, client ids mapped, version incremented."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A draft lab on a host with ports 20000-29999 and pool 172.20.0.0/16."""
        cls.templates = make_templates()
        cls.owner = make_user("alice")
        cls.host = make_host()

    def setUp(self) -> None:
        """A fresh draft lab for each test."""
        self.lab = make_lab(self.owner, self.host)

    def save(self, data: dict, version: int | None = None):
        """Save ``data`` on the lab."""
        return save_topology(self.lab, data, self.owner, version)

    def stored(self) -> dict:
        """The stored topology as a payload, with its current version."""
        return lab_payload(Lab.objects.get(pk=self.lab.pk))

    def node_data(self, data: dict, name: str) -> dict:
        """The payload node named ``name``."""
        return next(item for item in data["nodes"] if item["name"] == name)

    def test_create_maps_client_ids(self) -> None:
        """New elements get rows; the answer maps each client id to its row id."""
        data = two_routers()
        data["layout"] = {"zoom": 1.5, "pan": {"x": 10, "y": 0}}
        result = self.save(data)
        self.assertEqual(result.topology_version, 1)
        self.assertEqual(set(result.ids), {"new-1", "new-2", "new-3"})
        spine = Node.objects.get(pk=result.ids["new-1"])
        self.assertEqual((spine.name, spine.template.slug), ("spine1", "srl"))
        link = Link.objects.get(pk=result.ids["new-3"])
        self.assertEqual((link.a_node_id, link.b_node_id), (spine.pk, result.ids["new-2"]))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.topology_version, 1)
        self.assertEqual(self.lab.layout["zoom"], 1.5)
        self.assertTrue(result.validation.ok)

    def test_each_save_is_in_the_lab_activity(self) -> None:
        """A save is a finished topology_save operation with what it changed."""
        from apps.operations.models import Operation
        from apps.operations.services.activity import operation_title

        self.save(two_routers())
        data = self.stored()
        self.node_data(data, "spine1")["forwards"] = [forward("new-9", 22)]
        self.node_data(data, "leaf1")["x"] = 300.0
        self.save(data, version=1)
        first, second = Operation.objects.filter(lab=self.lab).order_by("id")
        self.assertEqual(
            (first.kind, first.status, first.user),
            (Operation.Kind.TOPOLOGY_SAVE, Operation.Status.SUCCEEDED, self.owner),
        )
        self.assertEqual(operation_title(first), "Topology saved: 2 nodes, 1 link added")
        self.assertIn("Link added: spine1:", first.log)
        self.assertEqual(operation_title(second), "Topology saved: 1 port forward added")
        self.assertIn("Port forward added: spine1:22/tcp", second.log)
        self.assertIn("Nodes moved", second.log)

    def test_round_trip(self) -> None:
        """Saving the stored payload again changes nothing but the version."""
        self.save(two_routers())
        before = self.stored()
        result = self.save(before, version=1)
        self.assertEqual(result.ids, {})
        after = self.stored()
        self.assertEqual(after["expected_version"], 2)
        self.assertEqual({**after, "expected_version": 1}, before)

    def test_update_keeps_ids_and_swaps_names(self) -> None:
        """Nodes are matched by id: two nodes can swap names, and links their interfaces."""
        result = self.save(two_routers())
        data = self.stored()
        spine = self.node_data(data, "spine1")
        leaf = self.node_data(data, "leaf1")
        spine["name"], leaf["name"] = "leaf1", "spine1"
        data["links"][0]["a_interface"], data["links"][0]["b_interface"] = "e1-2", "e1-3"
        self.save(data, version=1)
        self.assertEqual(Node.objects.get(pk=result.ids["new-1"]).name, "leaf1")
        self.assertEqual(Node.objects.get(pk=result.ids["new-2"]).name, "spine1")
        link = Link.objects.get(pk=result.ids["new-3"])
        self.assertEqual((link.a_interface, link.b_interface), ("e1-2", "e1-3"))

    def test_delete_node_deletes_links_forwards_and_configs(self) -> None:
        """A node left out is deleted with its links, forwards and saved configurations."""
        data = two_routers()
        data["nodes"][1]["forwards"] = [forward("new-4", 22)]
        result = self.save(data)
        leaf = Node.objects.get(pk=result.ids["new-2"])
        NodeConfig.objects.create(node=leaf, version=1, content="x", sha256="0" * 64)
        stored = self.stored()
        stored["nodes"] = [n for n in stored["nodes"] if n["name"] != "leaf1"]
        stored["links"] = []
        self.save(stored, version=1)
        self.assertEqual(list(self.lab.nodes.values_list("name", flat=True)), ["spine1"])
        self.assertFalse(Link.objects.filter(lab=self.lab).exists())
        self.assertFalse(PortForward.objects.filter(lab=self.lab).exists())
        self.assertFalse(NodeConfig.objects.filter(node_id=leaf.pk).exists())

    def test_volumes_matched_by_id(self) -> None:
        """A volume keeps its Docker name (its data) when its name, path or node change."""
        volume = {"id": "new-2", "name": "data", "path": "/var/lib/data"}
        result = self.save(payload([node("new-1", "app1", "linux", volumes=[volume])]))
        stored_volume = NodeVolume.objects.get(pk=result.ids["new-2"])
        docker_name = stored_volume.docker_name
        self.assertEqual(docker_name, f"netstudio-{self.lab.pk}-{stored_volume.pk}")
        data = self.stored()
        data["nodes"][0]["name"] = "collector"
        data["nodes"][0]["volumes"][0].update(name="db", path="/srv/db")
        self.save(data, version=1)
        stored_volume.refresh_from_db()
        self.assertEqual(
            (stored_volume.name, stored_volume.path, stored_volume.docker_name),
            ("db", "/srv/db", docker_name),
        )
        self.assertEqual(stored_volume.node.name, "collector")
        self.assertEqual(stored_volume.status, NodeVolume.Status.ACTIVE)
        # Whether it exists on the host, for the delete confirmations of the studio.
        self.assertIs(self.stored()["nodes"][0]["volumes"][0]["on_host"], False)
        NodeVolume.objects.filter(pk=stored_volume.pk).update(created_on_host_at=timezone.now())
        self.assertIs(self.stored()["nodes"][0]["volumes"][0]["on_host"], True)

    def test_volume_left_out_goes_to_remove_pending(self) -> None:
        """A volume missing from the payload keeps its row, ``node = NULL``, ``remove_pending``."""
        volumes = [
            {"id": "new-2", "name": "data", "path": "/data"},
            {"id": "new-3", "name": "logs", "path": "/logs"},
        ]
        result = self.save(payload([node("new-1", "app1", "linux", volumes=volumes)]))
        NodeVolume.objects.filter(lab=self.lab).update(created_on_host_at=timezone.now())
        data = self.stored()
        data["nodes"][0]["volumes"] = data["nodes"][0]["volumes"][:1]
        self.save(data, version=1)
        removed = NodeVolume.objects.get(pk=result.ids["new-3"])
        self.assertIsNone(removed.node_id)
        self.assertEqual(removed.status, NodeVolume.Status.REMOVE_PENDING)
        self.assertEqual((removed.name, removed.path), ("logs", "/logs"))
        self.assertEqual(removed.lab_id, self.lab.pk)
        self.assertEqual(len(self.stored()["nodes"][0]["volumes"]), 1)

    def test_volumes_of_a_deleted_node_go_to_remove_pending(self) -> None:
        """Deleting an app keeps its volume rows until the host removes them."""
        volume = {"id": "new-2", "name": "data", "path": "/data"}
        result = self.save(payload([node("new-1", "app1", "linux", volumes=[volume])]))
        NodeVolume.objects.filter(lab=self.lab).update(created_on_host_at=timezone.now())
        self.save(payload([], version=1), version=1)
        removed = NodeVolume.objects.get(pk=result.ids["new-2"])
        self.assertEqual((removed.node_id, removed.status), (None, "remove_pending"))

    def test_removed_volume_never_created_is_deleted(self) -> None:
        """A volume never created on the host has nothing to remove there: its row goes."""
        volume = {"id": "new-2", "name": "data", "path": "/data"}
        result = self.save(payload([node("new-1", "app1", "linux", volumes=[volume])]))
        self.save(payload([], version=1), version=1)
        self.assertFalse(NodeVolume.objects.filter(pk=result.ids["new-2"]).exists())

    def test_auto_address_kept_unless_fixed_elsewhere(self) -> None:
        """An automatic address is kept from one save to the next."""
        result = self.save(payload([node("new-1", "n1"), node("new-2", "n2")]))
        Node.objects.filter(pk=result.ids["new-1"]).update(mgmt_ipv4="172.20.3.11")
        data = self.stored()
        self.save(data, version=1)
        self.assertEqual(Node.objects.get(pk=result.ids["new-1"]).mgmt_ipv4, "172.20.3.11")
        data = self.stored()
        n2 = self.node_data(data, "n2")
        n2.update(mgmt_mode="fixed", mgmt_ipv4="172.20.3.11")
        self.save(data, version=2)
        self.assertIsNone(Node.objects.get(pk=result.ids["new-1"]).mgmt_ipv4)
        self.assertEqual(Node.objects.get(pk=result.ids["new-2"]).mgmt_ipv4, "172.20.3.11")

    def test_routers_stay_on_mgmt(self) -> None:
        """``mgmt_on`` is forced on for routers; an app off the network has no address."""
        data = payload(
            [
                node("new-1", "r1", mgmt_on=False),
                node(
                    "new-2",
                    "a1",
                    "linux",
                    mgmt_on=False,
                    mgmt_mode="fixed",
                    mgmt_ipv4="172.20.3.20",
                ),
            ]
        )
        result = self.save(data)
        self.assertTrue(Node.objects.get(pk=result.ids["new-1"]).mgmt_on)
        app = Node.objects.get(pk=result.ids["new-2"])
        self.assertEqual((app.mgmt_on, app.mgmt_ipv4), (False, None))

    def test_forwards_on_a_draft_lab(self) -> None:
        """Rules are written as deployed; a null host port is allocated in the host range."""
        data = payload(
            [node("new-1", "r1", forwards=[forward("new-2", 22), forward("new-3", 57400, 20500)])]
        )
        result = self.save(data)
        ssh = PortForward.objects.get(pk=result.ids["new-2"])
        self.assertEqual((ssh.host_port, ssh.status), (20000, PortForward.Status.DEPLOYED))
        self.assertEqual(PortForward.objects.get(pk=result.ids["new-3"]).host_port, 20500)
        data = self.stored()
        data["nodes"][0]["forwards"] = [
            f for f in data["nodes"][0]["forwards"] if f["node_port"] == 22
        ]
        self.save(data, version=1)
        self.assertEqual(
            list(PortForward.objects.filter(lab=self.lab).values_list("pk", flat=True)), [ssh.pk]
        )

    def test_allocated_port_skips_ports_used_outside_netstudio(self) -> None:
        """A port in use on the host per the last inventory is not allocated."""
        Host.objects.filter(pk=self.host.pk).update(
            bound_ports=[{"port": 20000, "protocol": "tcp", "holder": "sshd"}]
        )
        result = self.save(payload([node("new-1", "r1", forwards=[forward("new-2", 22)])]))
        self.assertEqual(PortForward.objects.get(pk=result.ids["new-2"]).host_port, 20001)

    def test_allocated_port_skips_the_payload_and_a_full_range_is_refused(self) -> None:
        """A port fixed in the same payload is skipped; no free port is a blocking error."""
        Host.objects.filter(pk=self.host.pk).update(port_range_start=20000, port_range_end=20001)
        rules = [forward("new-2", 22), forward("new-3", 23, 20000)]
        result = self.save(payload([node("new-1", "r1", forwards=rules)]))
        self.assertEqual(PortForward.objects.get(pk=result.ids["new-2"]).host_port, 20001)
        data = self.stored()
        data["nodes"][0]["forwards"].append(forward("new-4", 830))
        with self.assertRaises(TopologyInvalid) as caught:
            self.save(data, version=1)
        self.assertEqual(caught.exception.result.blocking[0].code, "no_free_host_port")
        self.assertEqual(PortForward.objects.filter(lab=self.lab).count(), 2)

    def test_saved_with_non_blocking_errors(self) -> None:
        """A lab with errors can be saved but not started."""
        data = two_routers()
        data["nodes"][0]["image_reference"] = "unknown.example.net/missing:1"
        result = self.save(data)
        self.assertFalse(result.validation.ok)
        self.assertEqual(validate(self.lab).errors[0].code, "image_missing")

    def test_blocking_errors_write_nothing(self) -> None:
        """A payload the database cannot store is refused as a whole."""
        data = two_routers()
        data["nodes"][1]["name"] = "spine1"
        with self.assertRaises(TopologyInvalid) as caught:
            self.save(data)
        self.assertEqual(caught.exception.result.blocking[0].code, "duplicate_name")
        self.assertFalse(Node.objects.filter(lab=self.lab).exists())
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.topology_version, 0)

    def test_blocking_errors_read_as_sentences(self) -> None:
        """The message of ``TopologyInvalid`` (the 422 ``error``) joins the errors as sentences."""
        errors = [
            Issue("node:1", "name", "duplicate_name", "Two nodes are named n1.", True),
            Issue("node:2", "template", "no_template", "No template t9", True),
            Issue("node:3", "image", "image_missing", "Not blocking", False),
        ]
        message = str(TopologyInvalid(ValidationResult(errors=errors)))
        self.assertEqual(message, "Two nodes are named n1. No template t9.")

    def test_stale_version_is_refused(self) -> None:
        """Optimistic locking: the version read must still be the stored one."""
        self.save(two_routers())
        with self.assertRaises(TopologyConflict) as caught:
            self.save(two_routers(), version=None)
        self.assertEqual((caught.exception.expected, caught.exception.current), (None, 1))
        data = self.stored()
        self.save(data, version=1)
        with self.assertRaises(TopologyConflict):
            self.save(data, version=1)

    def test_shared_test_topologies_save(self) -> None:
        """The shared test topologies load into a new lab (expected version null)."""
        for name in ("linux-3", "srl-2", "forwards"):
            with self.subTest(name=name):
                lab = make_lab(self.owner, self.host, name)
                result = save_topology(lab, load_topology(name), self.owner, None)
                self.assertEqual(result.validation.blocking, [])
                self.assertEqual(lab.nodes.count(), len(load_topology(name)["nodes"]))
        n1 = Node.objects.get(lab__name="linux-3", name="n1")
        self.assertEqual(n1.mgmt_ipv4, "172.20.251.11")
        self.assertEqual(NodeVolume.objects.get(node__lab__name="linux-3").path, "/data")


class DeployedLabTests(TestCase):
    """On a deployed lab only forwards change, and they become pending."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A running lab with one router and one deployed SSH rule."""
        templates = make_templates()
        cls.owner = make_user("alice")
        cls.lab = make_lab(cls.owner, make_host())
        data = payload([node("new-1", "r1", forwards=[forward("new-2", 22)])])
        result = save_topology(cls.lab, data, cls.owner, None)
        cls.ssh_id = result.ids["new-2"]
        cls.lab.transition_to(Lab.State.DEPLOYING, reason="test")
        cls.lab.transition_to(Lab.State.RUNNING, reason="test")
        cls.template = templates["srl"]

    def stored(self) -> dict:
        """The stored payload."""
        return lab_payload(Lab.objects.get(pk=self.lab.pk))

    def test_topology_is_read_only(self) -> None:
        """Renaming a node, moving it or adding one is refused while deployed."""
        changes = [
            lambda d: d["nodes"][0].update(name="r9"),
            lambda d: d["nodes"][0].update(x=50.0),
            lambda d: d["nodes"].append(node("new-5", "r2")),
            lambda d: d["lab"].update(mgmt_outbound=False),
        ]
        for change in changes:
            data = self.stored()
            change(data)
            with self.subTest(change=change), self.assertRaises(TopologyReadOnly):
                save_topology(self.lab, data, self.owner, 1)

    def test_forwards_become_pending(self) -> None:
        """A new rule is pending_add; a deployed rule left out becomes pending_remove."""
        data = self.stored()
        data["nodes"][0]["forwards"] = [forward("new-7", 80)]
        result = save_topology(self.lab, data, self.owner, 1)
        self.assertEqual(result.topology_version, 2)
        added = PortForward.objects.get(pk=result.ids["new-7"])
        self.assertEqual(added.status, PortForward.Status.PENDING_ADD)
        self.assertEqual(PortForward.objects.get(pk=self.ssh_id).status, "pending_remove")
        self.assertEqual(self.lab.pending_forward_changes, 2)
        # A pending_add rule left out is simply deleted; pending_remove stays.
        data = self.stored()
        data["nodes"][0]["forwards"] = []
        save_topology(self.lab, data, self.owner, 2)
        self.assertFalse(PortForward.objects.filter(pk=added.pk).exists())
        self.assertEqual(PortForward.objects.get(pk=self.ssh_id).status, "pending_remove")

    def test_rule_pending_removal_never_comes_back(self) -> None:
        """A payload still carrying a pending_remove rule does not revive it."""
        data = self.stored()
        data["nodes"][0]["forwards"] = []
        save_topology(self.lab, data, self.owner, 1)
        data = self.stored()
        self.assertEqual(data["nodes"][0]["forwards"][0]["status"], "pending_remove")
        result = save_topology(self.lab, data, self.owner, 2)
        self.assertEqual(PortForward.objects.get(pk=self.ssh_id).status, "pending_remove")
        self.assertEqual(result.validation.errors, [])
        # Destroyed: the studio no longer gets the rule, and a save that sends it deletes it.
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        stopped = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(lab_payload(stopped)["nodes"][0]["forwards"], [])
        data["expected_version"] = 3
        save_topology(stopped, data, self.owner, 3)
        self.assertFalse(PortForward.objects.filter(pk=self.ssh_id).exists())

    def test_host_port_held_by_a_rule_pending_removal(self) -> None:
        """An explicit host port of a rule pending removal is a validation error, not a 500:
        the old rule keeps the port until the redeploy (REST and MCP send explicit ports)."""
        port = PortForward.objects.get(pk=self.ssh_id).host_port
        data = self.stored()
        data["nodes"][0]["forwards"] = []
        save_topology(self.lab, data, self.owner, 1)
        data = self.stored()
        data["nodes"][0]["forwards"].append(forward("new-8", 2222, port))
        with self.assertRaises(TopologyInvalid) as caught:
            save_topology(self.lab, data, self.owner, 2)
        (issue,) = caught.exception.result.errors
        self.assertEqual(issue.code, "host_port_taken")
        self.assertIn("pending removal", issue.message)
        # The same in one save: the rule left out goes pending_remove and keeps its port.
        PortForward.objects.filter(pk=self.ssh_id).update(status="deployed")
        data = self.stored()
        data["nodes"][0]["forwards"] = [forward("new-9", 2222, port)]
        with self.assertRaises(TopologyInvalid):
            save_topology(self.lab, data, self.owner, 2)
        self.assertEqual(PortForward.objects.get(pk=self.ssh_id).status, "deployed")

    def test_update_images_at_start_can_change(self) -> None:
        """The "update images at start" setting is not the topology."""
        data = self.stored()
        data["lab"]["update_images_at_start"] = True
        save_topology(self.lab, data, self.owner, 1)
        self.assertTrue(Lab.objects.get(pk=self.lab.pk).update_images_at_start)

    def test_deployed_rule_cannot_be_edited(self) -> None:
        """A deployed rule is removed and added again, not edited; its description can change."""
        data = self.stored()
        data["nodes"][0]["forwards"][0]["description"] = "SSH access"
        save_topology(self.lab, data, self.owner, 1)
        self.assertEqual(PortForward.objects.get(pk=self.ssh_id).description, "SSH access")
        data = self.stored()
        data["nodes"][0]["forwards"][0]["node_port"] = 2222
        with self.assertRaises(TopologyInvalid) as caught:
            save_topology(self.lab, data, self.owner, 2)
        self.assertEqual(caught.exception.result.errors[0].code, "forward_deployed")
