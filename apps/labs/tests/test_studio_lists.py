"""The lists the studio shows as the server sends them.

The studio used to derive these in JavaScript (``model.js`` ``imageChoices``, ``repositoryOf``,
``interfaces``, ``advancedDefaults``, ``addNode`` defaults, ``deviceType``, ``memberIcon``,
``memberVendor``, ``onMgmt``; ``panel.js`` ``startupOptions`` labels). The server sends them
ready, per template (``template_data``), per stack member (``stack_data``), per stored node
(``studio_config`` ``startup``) and per node of a validation (``summary.image_choices``); these
tests are the Python side of the JavaScript tests removed with those functions.
"""

from django.test import TestCase

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_image
from apps.labs.models import NodeConfig
from apps.labs.services.studio import stack_data, startup_options, studio_config, template_data
from apps.labs.services.topology import parse_payload, save_topology
from apps.labs.services.topology.images import image_choices, repository_of
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack
from apps.labs.tests.topology_data import load_images, make_templates, node, payload, two_routers

COLLECTOR = "registry.example.com/prelude/collector"


class RepositoryTests(TestCase):
    """The repository of a reference (was ``repositoryOf``)."""

    def test_cuts_the_tag_not_the_port_of_a_registry(self) -> None:
        """The tag goes, the port of a registry stays."""
        self.assertEqual(repository_of(f"{COLLECTOR}:v1.3.0"), COLLECTOR)
        self.assertEqual(repository_of("localhost:5000/app"), "localhost:5000/app")
        self.assertEqual(repository_of("localhost:5000/app:2"), "localhost:5000/app")
        self.assertEqual(repository_of("nginx"), "nginx")
        self.assertEqual(repository_of(""), "")


class ImageChoicesTests(TestCase):
    """The images a node can take (was ``imageChoices``)."""

    LIBRARY = [
        "ghcr.io/srl-labs/network-multitool:latest",
        f"{COLLECTOR}:v1.2.0",
        f"{COLLECTOR}:v1.3.0",
        f"{COLLECTOR}:v1.3.0-rc.1",
        "registry.example.com/prelude/maestro:v0.1.0",
    ]

    def test_other_versions_of_the_image_of_the_node(self) -> None:
        """A Collector member on an app template naming another image: its versions are
        offered, not another repository of the library; the current image stays first when the
        library no longer has it."""
        app = make_template(
            "Multitool",
            category=Template.Category.APP,
            kind=Template.Kind.LINUX,
            default_image="ghcr.io/srl-labs/network-multitool:latest",
            port_forwards=(),
        )
        self.assertEqual(
            image_choices(f"{COLLECTOR}:v1.3.0-rc.1", app, self.LIBRARY),
            [
                "ghcr.io/srl-labs/network-multitool:latest",
                f"{COLLECTOR}:v1.2.0",
                f"{COLLECTOR}:v1.3.0",
                f"{COLLECTOR}:v1.3.0-rc.1",
            ],
        )
        self.assertEqual(image_choices("x/y:1", None, []), ["x/y:1"])
        self.assertEqual(image_choices("x/y:1", app, self.LIBRARY)[0], "x/y:1")

    def test_router_and_any_image(self) -> None:
        """A router offers the versions of its default image; an app that allows any image the
        whole library, unless the node carries another product's image."""
        router = make_template("cEOS", default_image="ceos:4.35.3F")
        self.assertEqual(
            image_choices("ceos:4.35.3F", router, ["ceos:4.34.2F", "ceos:4.35.3F", "srl:1"]),
            ["ceos:4.35.3F", "ceos:4.34.2F"],
        )
        anything = make_template(
            "Any",
            category=Template.Category.APP,
            kind=Template.Kind.LINUX,
            default_image="a:1",
            allow_any_image=True,
            port_forwards=(),
        )
        self.assertEqual(image_choices("a:1", anything, ["b:2", "a:1"]), ["a:1", "b:2"])
        self.assertEqual(image_choices(None, anything, ["b:2", "a:1"]), ["a:1", "b:2"])
        self.assertEqual(
            image_choices(f"{COLLECTOR}:v1", anything, ["b:2", f"{COLLECTOR}:v2"]),
            [f"{COLLECTOR}:v1", f"{COLLECTOR}:v2"],
        )

    def test_allowed_images_of_the_template(self) -> None:
        """The default image first, then the other images the template allows."""
        router = make_template("SR", default_image="srl:2", images=("srl:1",))
        self.assertEqual(image_choices(None, router, []), ["srl:2", "srl:1"])

    def test_template_without_image(self) -> None:
        """A template shipped without an image offers the whole library: the user picks the
        image an administrator uploaded or pulled. A node that already took one keeps it first."""
        ceos = make_template("cEOS", kind=Template.Kind.ARISTA_CEOS, default_image="")
        self.assertEqual(ceos.allowed_references(), [])
        library = ["ceos:4.35.3F", "srl:1"]
        self.assertEqual(image_choices(None, ceos, library), library)
        self.assertEqual(image_choices("ceos:4.35.3F", ceos, library), library)
        self.assertEqual(image_choices("gone:1", ceos, library), ["gone:1", *library])
        self.assertEqual(image_choices(None, ceos, []), [])


class TemplateListsTests(TestCase):
    """What a template sends ready for a new node (``template_data``)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The test templates."""
        cls.templates = make_templates()

    def test_image_choices_of_a_new_node(self) -> None:
        """The template images and the library versions of its default image."""
        data = template_data(self.templates["srl"])
        self.assertEqual(
            data["image_choices"], ["ghcr.io/nokia/srlinux:25.7.1", "ghcr.io/nokia/srlinux:25.10.5"]
        )

    def test_has_image(self) -> None:
        """The palette marks a template without an image; a new node of it has none."""
        self.assertTrue(template_data(self.templates["srl"])["has_image"])
        ceos = make_template("cEOS", kind=Template.Kind.ARISTA_CEOS, default_image="")
        data = template_data(ceos, ["ceos:4.35.3F"])
        self.assertFalse(data["has_image"])
        self.assertEqual(data["image_choices"], ["ceos:4.35.3F"])
        self.assertEqual(data["new_node"]["image_reference"], "")

    def test_interfaces(self) -> None:
        """The data interfaces from ``if_start`` (was ``model.interfaces``): XRd from 0."""
        self.assertEqual(template_data(self.templates["srl"])["interfaces"][:2], ["e1-1", "e1-2"])
        xrd = make_template("XRd", if_pattern="Gi0-0-0-{n}", if_start=0, if_max=3)
        self.assertEqual(template_data(xrd)["interfaces"], ["Gi0-0-0-0", "Gi0-0-0-1", "Gi0-0-0-2"])

    def test_new_node_defaults(self) -> None:
        """The node a drop creates, in the payload format, ids and name apart (was
        ``advancedDefaults`` and the defaults of ``addNode``)."""
        app = make_template(
            "Grafana",
            category=Template.Category.APP,
            kind=Template.Kind.LINUX,
            default_image="grafana/grafana:12.1.0",
            env=({"key": "GF_X", "value": "1"},),
            port_forwards=({"port": 3000, "protocol": "tcp", "description": "HTTP"},),
            volumes=({"name": "data", "path": "/var/lib/grafana"},),
        )
        new = template_data(app)["new_node"]
        self.assertEqual(new["template"], app.slug)
        self.assertEqual(new["image_reference"], "grafana/grafana:12.1.0")
        self.assertEqual(new["env"], {"GF_X": "1"})
        self.assertEqual(
            new["forwards"],
            [
                {
                    "node_port": 3000,
                    "protocol": "tcp",
                    "host_port": None,
                    "description": "HTTP",
                    # The template row described "HTTP" was saved as a web app (save_template).
                    "web": "http",
                }
            ],
        )
        self.assertEqual(new["volumes"], [{"name": "data", "path": "/var/lib/grafana"}])
        self.assertEqual(new["credentials"], {"username": "", "password": ""})
        self.assertEqual(
            (new["startup_choice"], new["mgmt_mode"], new["mgmt_on"]), ("latest", "auto", True)
        )
        self.assertNotIn("id", new)
        self.assertNotIn("name", new)
        # Such a node is a valid payload node once named and given an id.
        item = {**new, "id": "new-1", "name": "app1", "x": 0, "y": 0}
        item["forwards"] = [{**f, "id": "new-2"} for f in new["forwards"]]
        item["volumes"] = [{**v, "id": "new-3"} for v in new["volumes"]]
        parse_payload(payload([item]))
        # A router has no volumes.
        self.assertEqual(template_data(self.templates["srl"])["new_node"]["volumes"], [])

    def test_management_network(self) -> None:
        """Routers and firewalls are always on it; an app chooses (was ``onMgmt``)."""
        self.assertTrue(template_data(self.templates["srl"])["mgmt_always"])
        self.assertFalse(template_data(self.templates["linux"])["mgmt_always"])

    def test_boots_with_of_a_new_node(self) -> None:
        """A router offers the latest saved version and the template default; an app only its
        default (was ``startupOptions``)."""
        router = template_data(self.templates["srl"])["startup"]
        self.assertEqual(
            router["options"],
            [
                {"value": "latest", "label": "Latest saved version"},
                {"value": "template", "label": "Template default"},
            ],
        )
        self.assertFalse(router["fixed"])
        self.assertIn("No configuration saved yet", router["help"])
        app = template_data(self.templates["linux"])["startup"]
        self.assertEqual(app["options"], [{"value": "latest", "label": "Template default"}])
        self.assertTrue(app["fixed"])
        self.assertEqual(app["help"], "Apps keep no saved configuration.")


class StoredNodeListsTests(TestCase):
    """What the studio config and the validation send per node."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates, a lab with two routers saved."""
        cls.templates = make_templates()
        cls.user = make_user("ana")
        host = make_host()
        load_images(host)
        cls.lab = make_lab(cls.user, host, name="lab1")
        save_topology(cls.lab, parse_payload(two_routers()), cls.user, 0)

    def test_boots_with_lists_the_saved_versions(self) -> None:
        """A router without extraction (XRd) offers its versions like any other: latest with
        its number, each version, then the template default."""
        spine = self.lab.nodes.get(name="spine1")
        saved = NodeConfig.objects.create(
            node=spine, version=1, content="x", sha256="0" * 64, origin="manual", comment="base"
        )
        options = studio_config(self.lab, True)["startup"][str(spine.pk)]
        self.assertEqual(
            [o["value"] for o in options["options"]], ["latest", f"version:{saved.pk}", "template"]
        )
        self.assertEqual(options["options"][0]["label"], "Latest saved version (v1)")
        self.assertTrue(options["options"][1]["label"].startswith("v1, saved "))
        self.assertTrue(options["options"][1]["label"].endswith(": base"))
        self.assertIsNone(options["help"])
        xrd = make_template("XRd", config_extraction=False)
        self.assertEqual(startup_options(xrd, [])["fixed"], False)

    def test_image_choices_per_node_in_the_summary(self) -> None:
        """Each node of a studio validation has its choices, keyed by its target, its image
        first when the library does not have it; the REST API and MCP answers do not."""
        spine = self.lab.nodes.get(name="spine1")
        summary = studio_config(self.lab, True)["validation"]["summary"]
        self.assertEqual(
            summary["image_choices"][f"node:{spine.pk}"],
            ["ghcr.io/nokia/srlinux:25.7.1", "ghcr.io/nokia/srlinux:25.10.5"],
        )
        data = payload([node("new-1", "r1", image_reference="ghcr.io/nokia/srlinux:9")])
        make_image("ghcr.io/nokia/srlinux", "26.1.1")
        from apps.labs.services.topology_crud import TopologyCrud

        crud = TopologyCrud(self.user)
        self.assertNotIn(
            "image_choices",
            crud.validate(self.lab.pk, data)["summary"],
            "the REST API and the MCP tools do not get the list",
        )
        answer = crud.validate(self.lab.pk, data, images=True)
        self.assertEqual(
            answer["summary"]["image_choices"]["node:new-1"],
            [
                "ghcr.io/nokia/srlinux:9",
                "ghcr.io/nokia/srlinux:25.7.1",
                "ghcr.io/nokia/srlinux:25.10.5",
                "ghcr.io/nokia/srlinux:26.1.1",
            ],
        )


class StackMemberTests(TestCase):
    """The drawing of a stack member (was ``deviceType``, ``memberIcon``, ``memberVendor``)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates and the test stack."""
        cls.templates = make_templates()
        cls.stack = make_stack(vendor="Arolo")

    def test_icon_and_vendor_of_each_member(self) -> None:
        """The web member shows the vendor of its stack, the others their template's; each is
        drawn with the icon of its member, else of its template (as ``netmap.device_type``)."""
        templates = {t.slug: t for t in Template.objects.all()}
        members = {m["key"]: m for m in stack_data(self.stack, templates)["members"]}
        web = members[self.stack.web]
        self.assertEqual(web["vendor"], "Arolo")
        others = [m for key, m in members.items() if key != self.stack.web]
        self.assertTrue(others)
        for member in others:
            template = templates[member["node"]["template"]]
            self.assertEqual(member["vendor"], template.vendor)
            self.assertTrue(member["netmap_type"])
