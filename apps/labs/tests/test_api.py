"""Studio and map JSON API: ``topology``, ``validate``, ``map.json``,
``map-state.json``, with the shared test topologies and the evpn-fabric demo topology."""

import json
import re

from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.hosts.models import HostImage
from apps.labs.models import Lab, LabShare, Node, NodeVolume, PortForward
from apps.labs.services import netmap
from apps.labs.services.clab import render_clab_yaml, startup_file_paths
from apps.labs.services.topology import lab_payload, save_topology
from apps.labs.tests.helpers import make_app_template, make_host, make_lab, make_user
from apps.labs.tests.topology_data import (
    link,
    load_demo_topology,
    load_images,
    load_topology,
    make_demo_templates,
    node,
    payload,
    two_routers,
)
from apps.operations.models import Operation

#: Every payload the API is tested with: the shared test topologies and the evpn-fabric demo one.
TOPOLOGIES = {
    "linux-3": lambda: load_topology("linux-3"),
    "srl-2": lambda: load_topology("srl-2"),
    "evpn-fabric": load_demo_topology,
}


class ApiTestCase(TestCase):
    """A host with every library image loaded, the templates of the evpn-fabric demo topology and a
    lab owner."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Templates, host, owner and a draft lab."""
        cls.templates = make_demo_templates()
        cls.host = make_host()
        load_images(cls.host)
        cls.owner = make_user("alice")
        cls.lab = make_lab(cls.owner, cls.host)

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def url(self, name: str, lab: Lab | None = None) -> str:
        """Return the URL ``labs:<name>`` of ``lab`` (the draft lab by default)."""
        return reverse(f"labs:{name}", args=[(lab or self.lab).pk])

    def put(self, data, lab: Lab | None = None):
        """``PUT`` ``data`` as JSON to the topology of ``lab``."""
        body = data if isinstance(data, str | bytes) else json.dumps(data)
        return self.client.put(self.url("topology", lab), body, content_type="application/json")

    def validate(self, data, lab: Lab | None = None):
        """``POST`` ``data`` as JSON to the validation of ``lab``."""
        body = data if isinstance(data, str | bytes) else json.dumps(data)
        return self.client.post(self.url("validate", lab), body, content_type="application/json")

    def new_lab(self, name: str) -> Lab:
        """Create another draft lab of the owner."""
        return make_lab(self.owner, self.host, name)


class AccessTests(ApiTestCase):
    """Read access for the map, write access for the studio calls."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A reader, a writer, a viewer with a read-write share and a stranger."""
        super().setUpTestData()
        cls.reader = make_user("reader")
        cls.writer = make_user("writer")
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.stranger = make_user("stranger")
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        LabShare.objects.create(lab=cls.lab, user=cls.writer, access=LabShare.Access.WRITE)
        LabShare.objects.create(lab=cls.lab, user=cls.viewer, access=LabShare.Access.WRITE)

    def calls(self) -> dict:
        """Status of each call for the signed-in user."""
        return {
            "map": self.client.get(self.url("map")).status_code,
            "map-state": self.client.get(self.url("map-state")).status_code,
            "validate": self.validate(two_routers()).status_code,
            "topology": self.put(two_routers()).status_code,
        }

    def test_matrix(self) -> None:
        """Owner and writer do everything; reader and viewer read; a stranger gets 404."""
        expected = {
            self.reader: {"map": 200, "map-state": 200, "validate": 403, "topology": 403},
            self.viewer: {"map": 200, "map-state": 200, "validate": 403, "topology": 403},
            self.stranger: {"map": 404, "map-state": 404, "validate": 404, "topology": 404},
            self.writer: {"map": 200, "map-state": 200, "validate": 200, "topology": 200},
        }
        for user, statuses in expected.items():
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.calls(), statuses)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, 1)

    def test_anonymous_goes_to_login(self) -> None:
        """No session: redirect to the login page, nothing written."""
        self.client.logout()
        self.assertEqual(self.client.get(self.url("map")).status_code, 302)
        self.assertEqual(self.put(two_routers()).status_code, 302)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, 0)

    def test_csrf_token_required(self) -> None:
        """The studio sends the CSRF token in ``X-CSRFToken``; without it the save is refused."""
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        body = json.dumps(two_routers())
        url = self.url("topology")
        self.assertEqual(client.put(url, body, content_type="application/json").status_code, 403)
        client.get(reverse("core:home"))
        token = client.cookies["csrftoken"].value
        response = client.put(url, body, content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)

    def test_methods(self) -> None:
        """``topology`` takes PUT only, ``validate`` POST only, the map GET only."""
        self.assertEqual(self.client.get(self.url("topology")).status_code, 405)
        self.assertEqual(self.client.post(self.url("topology")).status_code, 405)
        self.assertEqual(self.client.get(self.url("validate")).status_code, 405)
        self.assertEqual(self.client.post(self.url("map")).status_code, 405)


class TopologySaveTests(ApiTestCase):
    """``PUT /labs/<id>/topology`` (``save_topology``)."""

    def test_topologies_save_and_map_back(self) -> None:
        """Each test topology saves, maps its client ids, and the map shows it."""
        for name, load in TOPOLOGIES.items():
            with self.subTest(topology=name):
                data = load()
                lab = self.new_lab(name)
                response = self.put(data, lab)
                self.assertEqual(response.status_code, 200, response.content)
                body = response.json()
                self.assertEqual(body["topology_version"], 1)
                self.assertEqual(body["errors"], [])
                client_ids = _client_ids(data)
                self.assertEqual(set(body["ids"]), client_ids)
                self.assertEqual(lab.nodes.count(), len(data["nodes"]))
                self.assertEqual(lab.links.count(), len(data["links"]))
                saved = lab_payload(Lab.objects.get(pk=lab.pk))
                self.assertEqual(
                    sorted(n["name"] for n in saved["nodes"]),
                    sorted(n["name"] for n in data["nodes"]),
                )
                drawn = self.client.get(self.url("map", lab)).json()
                self.assertEqual(len(drawn["devices"]), len(data["nodes"]))
                self.assertEqual(len(drawn["links"]), len(data["links"]))

    def test_resave_with_the_version_read(self) -> None:
        """The stored payload saves back with its version; the version goes up by one."""
        self.assertEqual(self.put(load_demo_topology()).status_code, 200)
        stored = lab_payload(Lab.objects.get(pk=self.lab.pk))
        stored["nodes"][0]["x"] = 999.0
        response = self.put(stored)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["topology_version"], 2)
        self.assertEqual(response.json()["ids"], {})
        # The stored topology comes back, read-only fields included.
        self.assertEqual(response.json()["topology"], lab_payload(Lab.objects.get(pk=self.lab.pk)))
        self.assertEqual(Node.objects.get(pk=stored["nodes"][0]["id"]).x, 999.0)

    def test_stale_version_is_a_conflict(self) -> None:
        """Two people saving from version 1: the second gets 409 with the current version."""
        self.put(two_routers())
        stored = lab_payload(Lab.objects.get(pk=self.lab.pk))
        self.assertEqual(self.put(stored).status_code, 200)
        response = self.put(stored)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "conflict")
        self.assertEqual(response.json()["topology_version"], 2)

    def test_bad_body_is_400(self) -> None:
        """Not JSON, or not a payload: 400 with a message, nothing written."""
        for body in ("{", b"\xff", "[]", json.dumps({"nodes": {}}), ""):
            with self.subTest(body=body):
                response = self.put(body)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json()["error"])
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, 0)

    def test_blocking_error_is_422(self) -> None:
        """Two nodes with one name: 422 with the issues on the payload ids, nothing written."""
        data = payload([node("new-1", "spine1"), node("new-2", "spine1")])
        response = self.put(data)
        self.assertEqual(response.status_code, 422)
        errors = response.json()["errors"]
        self.assertIn(
            {
                "target": "node:new-2",
                "field": "name",
                "code": "duplicate_name",
                "message": "Another node is named spine1.",
                "blocks_start": True,
            },
            errors,
        )
        self.assertEqual(self.lab.nodes.count(), 0)

    def test_saved_with_errors_that_do_not_block(self) -> None:
        """An interface out of range is reported, and the topology is saved."""
        data = payload(
            [node("new-1", "spine1"), node("new-2", "leaf1")],
            [link("new-3", "new-1", "e1-9", "new-2", "e1-1")],
        )
        response = self.put(data)
        self.assertEqual(response.status_code, 200)
        codes = [(e["target"], e["code"]) for e in response.json()["errors"]]
        self.assertEqual(codes, [("link:new-3", "interface_out_of_range")])
        self.assertEqual(self.lab.links.count(), 1)

    def test_deployed_lab(self) -> None:
        """Running lab: a topology change is 409 ``read_only``; a new forward is pending."""
        self.put(two_routers())
        Lab.objects.get(pk=self.lab.pk).transition_to(Lab.State.DEPLOYING, reason="test")
        Lab.objects.get(pk=self.lab.pk).transition_to(Lab.State.RUNNING, reason="test")
        stored = lab_payload(Lab.objects.get(pk=self.lab.pk))
        renamed = json.loads(json.dumps(stored))
        renamed["nodes"][0]["name"] = "spine9"
        response = self.put(renamed)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "read_only")
        stored["nodes"][0]["forwards"].append(
            {"id": "new-1", "node_port": 830, "protocol": "tcp", "host_port": None}
        )
        response = self.put(stored)
        self.assertEqual(response.status_code, 200, response.content)
        rule = PortForward.objects.get(pk=response.json()["ids"]["new-1"])
        self.assertEqual(rule.status, PortForward.Status.PENDING_ADD)


class ValidateTests(ApiTestCase):
    """``POST /labs/<id>/validate``: the same payload, the result, nothing written."""

    def test_topologies_are_valid(self) -> None:
        """The test topologies and the evpn-fabric demo one have no error."""
        for name, load in TOPOLOGIES.items():
            with self.subTest(topology=name):
                response = self.validate(load())
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["errors"], [])

    def test_issues_on_client_ids_and_nothing_written(self) -> None:
        """Errors and warnings carry the payload ids; the lab is untouched."""
        data = load_demo_topology()
        data["nodes"][1]["name"] = data["nodes"][0]["name"]
        data["nodes"][0]["image_reference"] = "unknown.example.com/nokia/srlinux:0.0.1"
        data["nodes"].append(node("new-99", "lonely"))
        response = self.validate(data)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        first, second = data["nodes"][0]["id"], data["nodes"][1]["id"]
        self.assertEqual(
            {(e["target"], e["code"]) for e in body["errors"]},
            {
                (f"node:{first}", "duplicate_name"),
                (f"node:{second}", "duplicate_name"),
                (f"node:{first}", "image_missing"),
            },
        )
        self.assertIn(
            ("node:new-99", "node_without_links"),
            {(w["target"], w["code"]) for w in body["warnings"]},
        )
        self.assertEqual(self.lab.nodes.count(), 0)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, 0)

    def test_unsendable_image_advice_suits_the_user(self) -> None:
        """No archive to send: a Lab user is told to ask an administrator, who gets the Images
        page (administrators manage the image library)."""
        HostImage.objects.filter(host=self.host).update(present=False)

        def advice() -> str:
            warnings = self.validate(two_routers()).json()["warnings"]
            return next(w["message"] for w in warnings if w["code"] == "image_not_sendable")

        message = advice()
        self.assertIn("ask an administrator to", message)
        self.assertNotIn("Images page", message)
        self.client.force_login(make_user("root", Role.ADMINISTRATOR))
        message = advice()
        self.assertIn("again from the Images page", message)
        self.assertNotIn("ask an administrator", message)

    def test_bad_body_is_400(self) -> None:
        """A body that is not a payload: 400."""
        response = self.validate({"links": [{"id": "new-1"}]})
        self.assertEqual(response.status_code, 400)
        self.assertIn("links[0]", response.json()["error"])


class ClabPreviewTests(ApiTestCase):
    """``POST /labs/<id>/clab-preview``: the file a save would deploy, nothing written."""

    def preview(self, data, lab: Lab | None = None):
        """``POST`` ``data`` as JSON to the YAML preview of ``lab``."""
        body = data if isinstance(data, str | bytes) else json.dumps(data)
        url = self.url("clab-preview", lab)
        return self.client.post(url, body, content_type="application/json")

    def stored_file(self, lab: Lab) -> str:
        """Return the ``.clab.yml`` of the stored topology of ``lab``."""
        lab = Lab.objects.get(pk=lab.pk)
        return render_clab_yaml(lab, startup_file_paths(lab))

    def test_same_file_as_after_the_save(self) -> None:
        """Each test topology: the preview is the file of the saved topology, nothing written."""
        for name, load in TOPOLOGIES.items():
            with self.subTest(topology=name):
                lab = self.new_lab(name)
                data = load()
                response = self.preview(data, lab)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(lab.nodes.count(), 0)
                self.assertEqual(Lab.objects.get(pk=lab.pk).topology_version, 0)
                self.assertEqual(self.put(data, lab).status_code, 200)
                # New volumes get their Docker name from their row id at the save.
                text = response.json()["yaml"]
                stored = self.stored_file(lab)
                if lab.volumes.exists():
                    self.assertIn(f"netstudio-{lab.pk}-<new-1>:", text)
                volume = re.compile(rf"netstudio-{lab.pk}-(\d+|<new-\d+>):")
                text, stored = volume.sub("VOLUME:", text), volume.sub("VOLUME:", stored)
                # So does the FORTIGATE_UUID of a new FortiGate node (a UUID5 of its id).
                if "FORTIGATE_UUID" in stored:
                    self.assertIn("FORTIGATE_UUID: <new-node>", text)
                uuid = re.compile(r"FORTIGATE_UUID: \S+")
                self.assertEqual(uuid.sub("UUID", text), uuid.sub("UUID", stored))

    def test_unsaved_changes_and_stale_version(self) -> None:
        """A rename not saved shows in the file; an old ``expected_version`` is no conflict."""
        self.put(two_routers())
        stored = lab_payload(Lab.objects.get(pk=self.lab.pk))
        before = self.stored_file(self.lab)
        stored["nodes"][0]["name"] = "core9"
        stored["expected_version"] = 0
        response = self.preview(stored)
        self.assertEqual(response.status_code, 200, response.content)
        text = response.json()["yaml"]
        self.assertIn("    core9:\n", text)
        self.assertEqual(self.stored_file(self.lab), before)
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, 1)

    def test_host_ports_and_volumes_as_a_save(self) -> None:
        """New forwards get the host ports a save would pick; a volume removal queues nothing."""
        template = make_app_template()
        data = payload(
            [
                node(
                    "new-1",
                    "grafana",
                    template.slug,
                    image_reference=template.default_image,
                    forwards=[
                        {"id": "new-2", "node_port": 3000, "protocol": "tcp", "host_port": None}
                    ],
                    volumes=[{"id": "new-3", "name": "data", "path": "/var/lib/grafana"}],
                )
            ]
        )
        self.assertEqual(self.put(data).status_code, 200)
        volume = NodeVolume.objects.get(lab=self.lab)
        NodeVolume.objects.filter(pk=volume.pk).update(created_on_host_at="2026-10-22T10:00Z")
        stored = lab_payload(Lab.objects.get(pk=self.lab.pk))
        stored["nodes"][0]["volumes"] = []
        stored["nodes"][0]["forwards"].append(
            {"id": "new-9", "node_port": 22, "protocol": "tcp", "host_port": None}
        )
        # Nor logs a volume removal or an operation that the rollback undoes.
        with (
            self.assertNoLogs("apps.operations", "INFO"),
            self.assertNoLogs("apps.labs.services.topology", "INFO"),
        ):
            response = self.preview(stored)
        self.assertEqual(response.status_code, 200, response.content)
        text = response.json()["yaml"]
        self.assertIn("- 20001:22/tcp", text)
        self.assertIn("- 20000:3000/tcp", text)
        self.assertNotIn("volumes:", text)
        self.assertEqual(PortForward.objects.filter(lab=self.lab).count(), 1)
        self.assertEqual(NodeVolume.objects.get(pk=volume.pk).status, NodeVolume.Status.ACTIVE)
        # The preview writes nothing: no operation but the topology save of the setup.
        self.assertFalse(
            Operation.objects.filter(lab=self.lab)
            .exclude(kind=Operation.Kind.TOPOLOGY_SAVE)
            .exists()
        )

    def test_blocking_error_is_422(self) -> None:
        """Two nodes with one name: no file, the issues as the save gives them."""
        response = self.preview(payload([node("new-1", "spine1"), node("new-2", "spine1")]))
        self.assertEqual(response.status_code, 422)
        self.assertIn("duplicate_name", {e["code"] for e in response.json()["errors"]})
        self.assertEqual(self.lab.nodes.count(), 0)

    def test_deployed_lab(self) -> None:
        """Running lab: a topology change is 409 ``read_only``; a new forward previews."""
        self.put(two_routers())
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        stored = lab_payload(Lab.objects.get(pk=self.lab.pk))
        renamed = json.loads(json.dumps(stored))
        renamed["nodes"][0]["name"] = "spine9"
        response = self.preview(renamed)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "read_only")
        stored["nodes"][0]["forwards"].append(
            {"id": "new-1", "node_port": 830, "protocol": "tcp", "host_port": None}
        )
        response = self.preview(stored)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn(":830/tcp", response.json()["yaml"])
        self.assertFalse(PortForward.objects.filter(lab=self.lab).exists())

    def test_bad_body_access_and_method(self) -> None:
        """400 for a body that is no payload; read access 403; POST only."""
        self.assertEqual(self.preview("{").status_code, 400)
        self.assertEqual(self.client.get(self.url("clab-preview")).status_code, 405)
        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        self.assertEqual(self.preview(two_routers()).status_code, 403)


class MapTests(ApiTestCase):
    """``map.json`` and ``map-state.json`` on the evpn-fabric demo topology."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The draft lab holds the evpn-fabric demo topology."""
        super().setUpTestData()
        cls.ids = save_topology(cls.lab, load_demo_topology(), cls.owner, None).ids
        cls.nodes = {n.name: n for n in cls.lab.nodes.select_related("template")}

    def device(self, data: dict, name: str) -> dict:
        """Return the device of node ``name``."""
        return next(d for d in data["devices"] if d["name"] == name)

    def start(self, **states: str) -> None:
        """Make the lab running, with the given node runtime states (running by default)."""
        lab = Lab.objects.get(pk=self.lab.pk)
        lab.transition_to(Lab.State.DEPLOYING, reason="test")
        lab.transition_to(Lab.State.RUNNING, reason="test")
        self.start_nodes(**states)

    def test_draft_map(self) -> None:
        """Positions, types, interfaces; no live state on a draft lab."""
        data = self.client.get(self.url("map")).json()
        self.assertEqual(data["metadata"]["name"], self.lab.name)
        self.assertEqual(data["metadata"]["topology_version"], 1)
        self.assertEqual(len(data["devices"]), 8)
        self.assertEqual(len(data["links"]), 9)
        spine1 = self.device(data, "spine1")
        self.assertEqual(spine1["id"], f"node-{self.nodes['spine1'].pk}")
        self.assertEqual(spine1["position"], {"x": 260.0, "y": 80.0})
        self.assertEqual(spine1["type"], "router")
        self.assertEqual(self.device(data, "fw1")["type"], "firewall")
        self.assertEqual(self.device(data, "app2")["type"], "server")
        self.assertEqual(self.device(data, "app1")["managementIp"], "172.20.3.41")
        self.assertEqual({d["status"] for d in data["devices"]}, {"unknown"})
        self.assertEqual({lk["status"] for lk in data["links"]}, {"unknown"})
        first = next(lk for lk in data["links"] if lk["source"]["interface"] == "e1-1")
        self.assertEqual(first["source"]["device"], spine1["id"])
        self.assertEqual(first["target"]["interface"], "eth1")
        rows = {row["key"]: row["value"] for row in self.device(data, "app1")["tooltip"]["rows"]}
        self.assertEqual(rows["Template"], "Linux")
        self.assertEqual(rows["Label"], "collector")
        self.assertEqual(rows["Image"], "ghcr.io/srl-labs/network-multitool:latest")

    def test_management_network(self) -> None:
        """``?mgmt=1``: one more device, a dashed link to each node on the network."""
        data = self.client.get(self.url("map") + "?mgmt=1").json()
        self.assertEqual(len(data["devices"]), 9)
        mgmt = self.device(data, "mgmt")
        self.assertEqual(mgmt["id"], netmap.MGMT_ID)
        self.assertEqual(mgmt["position"], {"x": 400.0, "y": 80.0 - netmap.MGMT_OFFSET_Y})
        mgmt_links = [lk for lk in data["links"] if lk["target"]["device"] == netmap.MGMT_ID]
        # app3 is off the management network.
        self.assertEqual(len(mgmt_links), 7)
        self.assertTrue(all(lk["dashed"] for lk in mgmt_links))
        app1 = self.device(data, "app1")
        app1_link = next(lk for lk in mgmt_links if lk["source"]["device"] == app1["id"])
        self.assertEqual(app1_link["source"]["interface"], "172.20.3.41")
        plain = self.client.get(self.url("map")).json()
        self.assertNotIn(netmap.MGMT_ID, [d["id"] for d in plain["devices"]])

    def test_live_state(self) -> None:
        """Running lab: node colours from the runtime state, links down next to a down node."""
        self.start(leaf2=Node.RuntimeState.EXITED, app3=Node.RuntimeState.PAUSED)
        data = self.client.get(self.url("map")).json()
        self.assertEqual(self.device(data, "spine1")["status"], "up")
        self.assertEqual(self.device(data, "leaf2")["status"], "down")
        self.assertEqual(self.device(data, "app3")["status"], "maintenance")
        names = {d["id"]: d["name"] for d in data["devices"]}
        status = {
            (names[lk["source"]["device"]], names[lk["target"]["device"]]): lk["status"]
            for lk in data["links"]
        }
        self.assertEqual(status[("spine1", "leaf1")], "up")
        self.assertEqual(status[("spine1", "leaf2")], "down")
        self.assertEqual(status[("leaf1", "app1")], "up")
        self.assertEqual(status[("leaf2", "app3")], "down")

    def test_link_status(self) -> None:
        """A link takes the worst status of its two ends; up only when both are up."""
        cases = {
            ("up", "up"): "up",
            ("up", "down"): "down",
            ("maintenance", "down"): "down",
            ("up", "maintenance"): "maintenance",
            ("up", "unknown"): "unknown",
            ("unknown", "unknown"): "unknown",
        }
        for (a, b), expected in cases.items():
            with self.subTest(a=a, b=b):
                self.assertEqual(netmap.link_status(a, b), expected)

    def test_map_state(self) -> None:
        """The polled state: lab status and poll interval, one entry per device and link."""
        response = self.client.get(self.url("map-state"))
        self.assertEqual(response["Cache-Control"], "no-store")
        draft = response.json()
        self.assertEqual(draft["lab"]["state"], "draft")
        self.assertFalse(draft["lab"]["live"])
        self.assertEqual(draft["lab"]["status"], "unknown")
        self.assertEqual(draft["lab"]["poll_seconds"], netmap.SLOW_POLL_SECONDS)
        self.assertEqual(draft["lab"]["topology_version"], 1)
        Lab.objects.get(pk=self.lab.pk).transition_to(Lab.State.DEPLOYING, reason="test")
        deploying = self.client.get(self.url("map-state")).json()
        self.assertEqual(deploying["lab"]["poll_seconds"], netmap.FAST_POLL_SECONDS)
        self.assertTrue(deploying["lab"]["live"])
        Lab.objects.get(pk=self.lab.pk).transition_to(Lab.State.RUNNING, reason="test")
        self.start_nodes(leaf2=Node.RuntimeState.EXITED)
        Lab.objects.get(pk=self.lab.pk).transition_to(Lab.State.DEGRADED, reason="test")
        live = self.client.get(self.url("map-state")).json()
        self.assertEqual(live["lab"]["status"], "degraded")
        devices = {d["id"]: d for d in live["devices"]}
        leaf2 = devices[f"node-{self.nodes['leaf2'].pk}"]
        self.assertEqual((leaf2["status"], leaf2["state"]), ("down", "exited"))
        self.assertEqual(len(live["devices"]), 8)
        self.assertEqual(len(live["links"]), 9)
        drawn = {lk["id"] for lk in self.client.get(self.url("map")).json()["links"]}
        self.assertEqual({lk["id"] for lk in live["links"]}, drawn)

    def start_nodes(self, **states: str) -> None:
        """Set the runtime state of each node (running by default)."""
        for name, row in self.nodes.items():
            row.runtime_state = states.get(name, Node.RuntimeState.RUNNING)
            row.save(update_fields=["runtime_state"])


def _client_ids(data: dict) -> set[str]:
    """Every client id of a payload: nodes, links, forwards and volumes."""
    ids = {item["id"] for item in data["nodes"] + data["links"]}
    for item in data["nodes"]:
        ids |= {sub["id"] for sub in item["forwards"] + item["volumes"]}
    return {element_id for element_id in ids if isinstance(element_id, str)}
