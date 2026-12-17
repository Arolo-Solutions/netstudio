"""Cabling studio page (``/labs/<id>/studio``) and its links."""

import json
import re

from django.test import TestCase

from apps.accounts.roles import Role
from apps.catalog.models import Template, TemplateImage
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, Link, Node, NodeConfig, PortForward
from apps.labs.services.studio import (
    node_configs,
    palette_groups,
    palette_templates,
    studio_config,
)
from apps.labs.services.topology import lab_payload, parse_payload, save_topology, validate
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import (
    SRL_IMAGE,
    load_images,
    make_demo_templates,
    two_routers,
)
from apps.operations.models import Operation


def embedded(html: str, element_id: str):
    """Return the JSON of the ``<script type="application/json" id=...>`` of the page."""
    match = re.search(rf'<script id="{element_id}" type="application/json">(.*?)</script>', html)
    assert match, f"no #{element_id} in the page"
    return json.loads(match.group(1))


class StudioTestCase(TestCase):
    """The templates of the evpn-fabric demo topology, a host with every image and a draft lab with
    two routers."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Templates, host, owner, reader, stranger and the lab."""
        cls.templates = make_demo_templates()
        cls.host = make_host()
        load_images(cls.host)
        cls.owner = make_user("alice")
        cls.reader = make_user("reader")
        cls.stranger = make_user("stranger")
        cls.lab = make_lab(cls.owner, cls.host)
        save_topology(cls.lab, parse_payload(two_routers()), cls.owner, None)
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)

    def url(self, lab: Lab | None = None) -> str:
        """Return the studio URL of ``lab`` (the draft lab by default)."""
        return f"/labs/{(lab or self.lab).pk}/studio"

    def page(self, user=None, lab: Lab | None = None):
        """GET the studio as ``user`` (the owner by default)."""
        self.client.force_login(user or self.owner)
        return self.client.get(self.url(lab))


class StudioPageTests(StudioTestCase):
    """What the page embeds and shows for each access."""

    def test_owner(self) -> None:
        """Editable: the palette, the topology, the templates and an unlocked configuration."""
        response = self.page()
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lab/studio.html")
        self.assertEqual(embedded(html, "studio-topology"), lab_payload(self.lab))
        config = embedded(html, "studio-config")
        self.assertFalse(config["locked"])
        self.assertEqual(config["urls"]["save"], f"/labs/{self.lab.pk}/topology")
        self.assertEqual(config["name_prefix"], {"router": "r", "firewall": "fw", "app": "app"})
        slugs = {t["slug"] for t in embedded(html, "studio-templates")}
        self.assertEqual(slugs, {t.slug for t in self.templates.values()})
        self.assertIn('data-template="fortigate"', html)
        # A work surface: the app rail folds to its icons under 1600 px (main.js).
        self.assertIn('<body class="ar-app" data-rail-compact hx-headers=', html)
        # The palette search finds a template by its category too.
        self.assertRegex(html, r'data-template="fortigate" data-search="[^"]*firewalls"')
        self.assertIn('id="st-palette"', html)
        self.assertNotIn('id="st-locked"', html)
        self.assertNotIn("st-is-locked", html)
        self.assertIn("js/studio/main.js", html)
        self.assertIn("libs/netmap-7de6e9d.js", html)
        self.assertIn("js/mapfit.js", html)  # fit with a zoom cap
        # Undo and redo, off until a first edit (static/js/studio/history.js).
        for verb, keys in (("undo", "Undo (Ctrl+Z)"), ("redo", "Redo (Ctrl+Y)")):
            self.assertIn(f'id="st-{verb}" title="{keys}" aria-label="{keys}" disabled', html)

    def test_reader_is_locked(self) -> None:
        """Read access opens the studio locked: no save, nothing to drag, no link."""
        html = self.page(self.reader).content.decode()
        self.assertTrue(embedded(html, "studio-config")["locked"])
        self.assertIn("Read-only access: the topology cannot change", html)
        self.assertIn('id="st-save" disabled', html)
        config = embedded(html, "studio-config")
        self.assertFalse(config["forwards_editable"])
        self.assertNotIn('id="st-link"', html)  # no Link mode: Shift + click
        self.assertNotIn('id="st-undo"', html)  # nothing to undo
        self.assertIn('draggable="false"', html)
        self.assertNotIn('draggable="true"', html)

    def test_deployed_lab_is_locked(self) -> None:
        """A deployed lab opens locked for its owner too, with the way out."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        html = self.page().content.decode()
        self.assertTrue(embedded(html, "studio-config")["locked"])
        self.assertIn("The lab is running: the topology is read-only", html)
        self.assertIn("Stop the lab", html)
        # Its port forwards still change: Save turns on once one changes (studio JS),
        # it starts off; no instruction to add nodes.
        self.assertTrue(embedded(html, "studio-config")["forwards_editable"])
        self.assertIn('id="st-save" disabled', html)
        self.assertNotIn("Drag a template", html)
        self.assertNotIn('id="st-link"', html)  # no Link mode: Shift + click

    def test_access(self) -> None:
        """No access: 404; anonymous: the login page; only GET."""
        self.assertEqual(self.page(self.stranger).status_code, 404)
        self.client.logout()
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/login/"))
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.url()).status_code, 405)

    def test_viewer_with_write_share_cannot_edit(self) -> None:
        """A viewer never writes, even with a read-write share: locked."""
        viewer = make_user("viewer", Role.VIEWER)
        LabShare.objects.create(lab=self.lab, user=viewer, access=LabShare.Access.WRITE)
        html = self.page(viewer).content.decode()
        self.assertTrue(embedded(html, "studio-config")["locked"])
        # The banner says the role reads only: no write access to ask for.
        self.assertIn("Your role is Viewer", html)
        self.assertNotIn("Ask the owner of the lab for write access", html)


class TopBarTests(StudioTestCase):
    """Validate, YAML and the lifecycle button of the top bar."""

    def bar(self, user=None) -> str:
        """Return the page as ``user``."""
        return self.page(user).content.decode()

    def set_state(self, state: str) -> None:
        """Put the lab in ``state``."""
        Lab.objects.filter(pk=self.lab.pk).update(state=state)

    def test_urls(self) -> None:
        """The studio gets the preview, the stored file and the start dialog."""
        urls = embedded(self.bar(), "studio-config")["urls"]
        self.assertEqual(urls["preview"], f"/labs/{self.lab.pk}/clab-preview")
        self.assertEqual(urls["clab"], f"/labs/{self.lab.pk}/clab.yml")
        self.assertEqual(urls["start"], f"/labs/{self.lab.pk}/start")
        self.assertEqual(urls["state"], f"/labs/{self.lab.pk}/map-state.json")

    def test_draft_and_stopped_offer_start(self) -> None:
        """Draft and stopped: Start (the script saves first, then opens the start dialog)."""
        for state in (Lab.State.DRAFT, Lab.State.STOPPED):
            with self.subTest(state=state):
                self.set_state(state)
                html = self.bar()
                self.assertIn('id="st-validate"', html)
                self.assertIn('id="st-yaml"', html)
                self.assertIn('id="st-yaml-modal"', html)
                self.assertIn('id="st-check"', html)
                self.assertRegex(html, r'id="st-start" data-action="start">.*Start</button>')
                self.assertNotIn('id="st-stop"', html)

    def test_failed_offers_retry(self) -> None:
        """A failed lab: Retry start."""
        self.set_state(Lab.State.FAILED)
        self.assertRegex(self.bar(), r'id="st-start" data-action="start">.*Retry start</button>')

    def test_deployed_offers_stop(self) -> None:
        """Running or degraded: Stop opens the stop dialog; paused: Stop too."""
        stop = f'hx-get="/labs/{self.lab.pk}/stop" hx-target="#modal-container"'
        for state, label in (("running", "Stop"), ("degraded", "Stop"), ("paused", "Stop")):
            with self.subTest(state=state):
                self.set_state(state)
                html = self.bar()
                self.assertIn(stop, html)
                self.assertRegex(html, rf'id="st-stop" data-action="stop".*{label}</a>')
                self.assertNotIn('id="st-start"', html)

    def test_offline_host_shows_unknown(self) -> None:
        """A running lab on an offline host: Unknown as on the lab page, Stop disabled."""
        self.set_state(Lab.State.RUNNING)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        html = self.bar()
        self.assertIn(">Unknown</span>", html)
        self.assertNotIn('class="badge--green"', html)
        self.assertRegex(html, r'id="st-stop" disabled title="Host [^"]+ is offline')
        self.assertNotIn(f'hx-get="/labs/{self.lab.pk}/stop"', html)
        self.assertIn("is offline: the lab state is unknown, the topology is read-only", html)
        self.assertNotIn("The lab is running", html)
        self.assertNotIn('id="st-apply"', html)

    def test_lab_without_node_has_start_disabled(self) -> None:
        """No node: Start is disabled with the reason, as on the lab page."""
        empty = make_lab(self.owner, self.host, name="empty-lab")
        html = self.page(lab=empty).content.decode()
        self.assertRegex(html, r'id="st-start" data-action="start" disabled title="Add nodes first')

    def test_apply_now_only_with_pending_changes(self) -> None:
        """Apply now shows only with saved changes waiting, as on the Access tab."""
        self.set_state(Lab.State.RUNNING)
        html = self.bar()
        self.assertRegex(html, r'id="st-apply"[^>]* hidden>')
        self.assertIn("css/labs.css", html, "the dialog gets the layout of the lab page")
        PortForward.objects.create(
            lab=self.lab,
            node=self.lab.nodes.first(),
            node_port=8080,
            protocol="tcp",
            host_port=20000,
            status=PortForward.Status.PENDING_ADD,
        )
        self.assertNotRegex(self.bar(), r'id="st-apply"[^>]* hidden>')

    def test_transition_and_busy_disable(self) -> None:
        """In transition, or while an operation runs, the button is disabled."""
        self.set_state(Lab.State.DEPLOYING)
        self.assertIn('id="st-stop" disabled', self.bar())
        self.set_state(Lab.State.DRAFT)
        Operation.objects.create(kind=Operation.Kind.LAB_START, lab=self.lab, host=self.host)
        self.assertIn('id="st-start" data-action="start" disabled', self.bar())

    def test_read_access_has_no_lifecycle_button(self) -> None:
        """Read access: Validate and YAML only."""
        html = self.bar(self.reader)
        self.assertIn('id="st-validate"', html)
        self.assertIn('id="st-yaml"', html)
        self.assertNotIn('id="st-start"', html)
        self.assertNotIn('id="st-stop"', html)


class InspectorDataTests(StudioTestCase):
    """What the inspector reads from the page besides the topology."""

    def test_only_an_administrator_can_pull_a_missing_image(self) -> None:
        """The studio shows its Pull button to administrators, with the URL it posts to."""
        from apps.accounts.roles import Role
        from apps.labs.tests.helpers import make_user

        admin = make_user("root", Role.ADMINISTRATOR)
        config = studio_config(self.lab, True, admin)
        self.assertTrue(config["can_pull"])
        self.assertEqual(config["urls"]["pull_reference"], "/images/pull/reference")
        self.assertEqual(config["urls"]["pull_status"], "/images/0/pull-status")
        self.assertFalse(studio_config(self.lab, True, self.owner)["can_pull"])
        self.assertFalse(studio_config(self.lab, True)["can_pull"])
        # The Images page, where an administrator gets the image a template lacks.
        self.assertEqual(config["urls"]["images"], "/images/")
        self.assertEqual(studio_config(self.lab, True, self.owner)["urls"]["images"], "")

    def test_palette_marks_a_template_without_image(self) -> None:
        """A template shipped without an image says so in the palette."""
        from apps.catalog.models import Template

        Template.objects.filter(slug="fortigate").update(default_image="")
        html = self.page().content.decode()
        self.assertIn('st-pal--noimage" draggable="true" data-template="fortigate"', html)
        self.assertIn('<small class="st-pal-sub">No image yet</small>', html)
        self.assertIn('data-tip="FortiGate: no image yet"', html)
        self.assertEqual(html.count("st-pal--noimage"), 1)

    def test_host_mgmt_library_and_validation(self) -> None:
        """Host, management network before allocation, library and the stored validation."""
        config = studio_config(self.lab, True)
        self.assertEqual(
            config["host"],
            {
                "name": "lab-host-1",
                "address": "lab-host-1.example.com",
                "port_range": "20000-29999",
            },
        )
        self.assertEqual(
            config["mgmt"],
            {
                "subnet": None,
                "gateway": None,
                "external": None,
                "pool": "172.20.0.0/16",
                "prefix_len": 24,
            },
        )
        stored = validate(self.lab).as_dict()
        self.assertEqual({key: config["validation"][key] for key in ("errors", "warnings")}, stored)
        self.assertEqual(config["validation"]["summary"]["errors"], len(stored["errors"]))
        spine = self.lab.nodes.get(name="spine1")
        self.assertEqual(config["startup"][str(spine.pk)]["options"][0]["value"], "latest")
        self.assertIn(
            SRL_IMAGE, config["validation"]["summary"]["image_choices"][f"node:{spine.pk}"]
        )

    def test_allocated_subnet_and_free_memory(self) -> None:
        """Once allocated, the subnet and its gateway; the free memory of the host in MB."""
        Lab.objects.filter(pk=self.lab.pk).update(mgmt_subnet="172.20.3.0/24")
        self.host.facts = {"memory_free_bytes": 3 * 1024**3}
        self.host.save(update_fields=["facts"])
        lab = Lab.objects.get(pk=self.lab.pk)
        config = studio_config(lab, True)
        self.assertEqual(
            (config["mgmt"]["subnet"], config["mgmt"]["gateway"]), ("172.20.3.0/24", "172.20.3.1")
        )
        self.assertEqual(config["validation"]["summary"]["memory"]["free_mb"], 3072)

    def test_saved_configurations_newest_first(self) -> None:
        """The versions of each node for "Boots with", keyed by node id."""
        r1 = self.lab.nodes.get(name="spine1")
        for version in (1, 2):
            NodeConfig.objects.create(
                node=r1,
                version=version,
                content="x",
                sha256="0" * 64,
                origin="manual",
                comment="BGP OK" if version == 2 else "",
            )
        configs = node_configs(self.lab)[str(r1.pk)]
        self.assertEqual([c["version"] for c in configs], [2, 1])
        self.assertEqual(configs[0]["comment"], "BGP OK")
        self.assertRegex(configs[0]["date"], r"\w")

    def test_allowed_images(self) -> None:
        """A template offers its default image first, then its allowed images; an app
        template may allow the whole library."""
        template = Template.objects.get(slug="srl")
        TemplateImage.objects.create(template=template, reference="ghcr.io/nokia/srlinux:24.10.1")
        TemplateImage.objects.get_or_create(template=template, reference=template.default_image)
        Template.objects.filter(category="app").update(allow_any_image=True)
        make_image("ghcr.io/other/tool", "1")
        templates = {t["slug"]: t for t in palette_templates(self.lab)}
        self.assertEqual(
            templates["srl"]["image_choices"][:2],
            [template.default_image, "ghcr.io/nokia/srlinux:24.10.1"],
        )
        self.assertNotIn("ghcr.io/other/tool:1", templates["srl"]["image_choices"])
        self.assertIn("ghcr.io/other/tool:1", templates["web-server"]["image_choices"])

    def test_page_embeds_the_validation(self) -> None:
        """An error of the stored topology reaches the page, on its element."""
        r1 = self.lab.nodes.get(name="spine1")
        Node.objects.filter(pk=r1.pk).update(image_reference="unknown.example.net/missing:1")
        html = self.page().content.decode()
        errors = embedded(html, "studio-config")["validation"]["errors"]
        self.assertIn(
            {
                "target": f"node:{r1.pk}",
                "field": "image_reference",
                "code": "image_missing",
                "message": "Image unknown.example.net/missing:1 is not in the library.",
                "blocks_start": True,
            },
            errors,
        )
        self.assertIn('id="st-mgmt"', html)


class PaletteTests(StudioTestCase):
    """Templates of the palette."""

    def test_disabled_template(self) -> None:
        """A disabled template leaves the palette; the studio still knows it while a node uses
        it, and forgets it otherwise."""
        Template.objects.filter(slug="srl").update(enabled=False)
        unused = make_template("Old router", default_image="old:1", enabled=False)
        templates = {t["slug"]: t for t in palette_templates(self.lab)}
        self.assertFalse(templates["srl"]["enabled"])
        self.assertNotIn(unused.slug, templates)
        html = self.page().content.decode()
        self.assertNotIn('data-template="srl"', html)
        self.assertIn('data-template="arista-ceos"', html)

    def test_template_defaults(self) -> None:
        """Each template carries what a new node takes from it."""
        templates = {t["slug"]: t for t in palette_templates(self.lab)}
        self.assertEqual(
            templates["fortigate"],
            {
                "slug": "fortigate",
                "name": "FortiGate",
                "category": "firewall",
                "vendor": "Fortinet",
                "kind": "fortinet_fortigate",
                "netmap_type": "firewall",
                "icon_url": "",
                "image_choices": ["vrnetlab/fortinet_fortigate:7.4.5"],
                "has_image": True,
                "config_extraction": True,
                "keeps_configs": True,
                "startup": {
                    "options": [
                        {"value": "latest", "label": "Latest saved version"},
                        {"value": "template", "label": "Template default"},
                    ],
                    "help": "No configuration saved yet: the latest saved version is the"
                    " template default.",
                    "fixed": False,
                },
                "interfaces": [f"port{n}" for n in range(1, 11)],
                "mgmt_always": True,
                "enabled": True,
                "type": "",
                "login": "",
                "credentials_username": "",
                "has_license": False,
                "new_node": {
                    "template": "fortigate",
                    "image_reference": "vrnetlab/fortinet_fortigate:7.4.5",
                    "label": "",
                    "icon": "",
                    "cpu": 2.0,
                    "memory_mb": 4096,
                    "env": {},
                    "exec": [],
                    "type": "",
                    "credentials": {"username": "", "password": ""},
                    "license": None,
                    "entrypoint": "",
                    "cmd": "",
                    "startup_delay": 0,
                    "stages": {},
                    "enforce_startup_config": False,
                    "suppress_startup_config": False,
                    "advanced": {},
                    "files": [],
                    "startup_choice": "latest",
                    "startup_version": None,
                    "mgmt_on": True,
                    "mgmt_mode": "auto",
                    "mgmt_ipv4": None,
                    "forwards": [
                        {
                            "node_port": 22,
                            "protocol": "tcp",
                            "host_port": None,
                            "description": "SSH",
                        }
                    ],
                    "volumes": [],
                },
                "services": [],
            },
        )
        self.assertEqual(
            templates["web-server"]["new_node"]["volumes"],
            [{"name": "html", "path": "/usr/share/nginx/html"}],
        )

    def test_groups(self) -> None:
        """Groups in palette order, each with its enabled templates, empty ones left out."""
        groups = palette_groups(palette_templates(self.lab))
        self.assertEqual([g["title"] for g in groups], ["Routers", "Firewalls", "Apps"])
        self.assertEqual(
            [t["slug"] for t in groups[0]["items"]], ["arista-ceos", "nokia-srlinux", "srl"]
        )
        Template.objects.filter(category="firewall").update(enabled=False)
        groups = palette_groups(palette_templates(self.lab))
        self.assertEqual([g["title"] for g in groups], ["Routers", "Apps"])

    def test_stacks_come_before_the_apps(self) -> None:
        """With stacks to offer, their group sits between the firewalls and the apps."""
        groups = palette_groups(palette_templates(self.lab), with_stacks=True)
        self.assertEqual([g["title"] for g in groups], ["Routers", "Firewalls", "Stacks", "Apps"])
        without_apps = palette_groups(
            [t for t in palette_templates(self.lab) if t["category"] != "app"], with_stacks=True
        )
        self.assertEqual(without_apps[-1]["title"], "Stacks")


class StudioSaveTests(StudioTestCase):
    """The payload the studio script builds saves as is (static/js/studio/model.js)."""

    def test_new_nodes_and_link(self) -> None:
        """Two nodes added from the palette and cabled: client ids for the nodes, the link and
        the proposed forwards and volumes; the answer maps each of them to its row id."""
        self.client.force_login(self.owner)
        html = self.page().content.decode()
        body = embedded(html, "studio-topology")
        body["nodes"].append(
            _studio_node("new-1", "fw1", "fortigate", "vrnetlab/fortinet_fortigate:7.4.5", 100, 40)
        )
        app = _studio_node("new-3", "app1", "web-server", "nginx:1.29-alpine", 200, 40)
        app["cpu"], app["memory_mb"], app["forwards"] = 1.0, 256, []
        app["volumes"] = [{"id": "new-4", "name": "html", "path": "/usr/share/nginx/html"}]
        body["nodes"].append(app)
        body["links"].append(
            {
                "id": "new-5",
                "a_node": "new-1",
                "a_interface": "port1",
                "b_node": "new-3",
                "b_interface": "eth1",
                "label": "",
                "mtu": None,
            }
        )
        body["layout"] = {"zoom": 1.5, "pan": {"x": 10, "y": 20}}
        response = self.client.put(
            f"/labs/{self.lab.pk}/topology", json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        ids = response.json()["ids"]
        self.assertEqual(set(ids), {"new-1", "new-2", "new-3", "new-4", "new-5"})
        fw = Node.objects.get(pk=ids["new-1"])
        self.assertEqual((fw.name, fw.x, fw.y), ("fw1", 100, 40))
        self.assertEqual(fw.port_forwards.get().node_port, 22)
        link = Link.objects.get(pk=ids["new-5"])
        self.assertEqual((link.a_node_id, link.b_node_id), (ids["new-1"], ids["new-3"]))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.layout, {"zoom": 1.5, "pan": {"x": 10, "y": 20}})


def _studio_node(node_id: str, name: str, template: str, image: str, x: int, y: int) -> dict:
    """Return a node as ``StudioModel.addNode`` builds it, with the template's SSH forward."""
    return {
        "id": node_id,
        "name": name,
        "template": template,
        "image_reference": image,
        "label": "",
        "cpu": 2.0,
        "memory_mb": 4096,
        "env": {},
        "startup_choice": "latest",
        "startup_version": None,
        "mgmt_on": True,
        "mgmt_mode": "auto",
        "mgmt_ipv4": None,
        "x": x,
        "y": y,
        "forwards": [
            {
                "id": "new-2",
                "node_port": 22,
                "protocol": "tcp",
                "host_port": None,
                "description": "SSH",
            }
        ],
        "volumes": [],
    }


class StudioLinkTests(StudioTestCase):
    """Ways into the studio: lab list rows and the Topology tab."""

    def test_lab_list_row(self) -> None:
        """Each row of the lab list links to the studio of its lab."""
        self.client.force_login(self.owner)
        html = self.client.get("/").content.decode()
        self.assertIn(f'href="/labs/{self.lab.pk}/studio"', html)

    def test_topology_tab(self) -> None:
        """Open studio on an editable lab, read-only studio on a deployed one."""
        self.client.force_login(self.owner)
        html = self.client.get(f"/labs/{self.lab.pk}/?tab=topology").content.decode()
        self.assertIn(f'href="/labs/{self.lab.pk}/studio"', html)
        self.assertIn("Open studio</a>", html)
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        html = self.client.get(f"/labs/{self.lab.pk}/?tab=topology").content.decode()
        self.assertIn("Open studio (read-only)", html)


class GeneratedNameTests(TestCase):
    """``next_node_name`` and ``next_instance_name``: the names the MCP edits propose, the
    same rule as the studio's ``nextName`` and ``nextInstanceName``."""

    def test_next_node_name(self) -> None:
        """The first free number of the prefix of the category; ``n`` for another one."""
        from apps.labs.services.studio import next_node_name

        self.assertEqual(next_node_name(Template.Category.ROUTER, []), "r1")
        self.assertEqual(next_node_name(Template.Category.ROUTER, ["r1", "r3"]), "r2")
        self.assertEqual(next_node_name(Template.Category.FIREWALL, ["r1"]), "fw1")
        self.assertEqual(next_node_name(Template.Category.APP, ["app1"]), "app2")
        self.assertEqual(next_node_name("other", []), "n1")

    def test_next_instance_name(self) -> None:
        """An instance name is free when no instance holds it and no node holds a member name."""
        from types import SimpleNamespace

        from apps.labs.services.studio import next_instance_name

        stack = SimpleNamespace(
            instance_name="maestro", web="web", members=[{"key": "web"}, {"key": "db"}]
        )
        self.assertEqual(next_instance_name(stack, [], []), "maestro1")
        self.assertEqual(next_instance_name(stack, ["maestro1-db"], []), "maestro2")
        self.assertEqual(next_instance_name(stack, [], ["maestro1", "maestro2"]), "maestro3")
