"""The ``web`` field of a forward: inherited on creation (issue #4)."""

from django.test import TestCase

from apps.catalog.models import TemplatePortForward
from apps.labs.models import PortForward
from apps.labs.services.forwards import NewForward, change_forwards, default_web
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.topology_data import make_templates, node, payload

HTTPS = PortForward.Web.HTTPS
HTTP = PortForward.Web.HTTP
NONE = PortForward.Web.NONE


def forward(forward_id, node_port: int, description: str = "", protocol: str = "tcp") -> dict:
    """Return a payload forward rule."""
    return {
        "id": forward_id,
        "node_port": node_port,
        "protocol": protocol,
        "host_port": None,
        "description": description,
    }


class WebFixture(TestCase):
    """The app template forwards 4060/tcp as an HTTPS web app."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Templates, a host, an owner; the Linux template has a web forward on 4060."""
        cls.templates = make_templates()
        TemplatePortForward.objects.create(
            template=cls.templates["linux"], port=4060, protocol="tcp", web=HTTPS
        )
        cls.owner = make_user("owner")
        cls.host = make_host()

    def setUp(self) -> None:
        """A fresh draft lab with an app node on the management network."""
        self.lab = make_lab(self.owner, self.host, mgmt_subnet="172.20.3.0/24")
        self.app = make_node(self.lab, self.templates["linux"], "maestro")

    def _stored(self) -> dict:
        """The stored topology as a payload."""
        from apps.labs.models import Lab
        from apps.labs.services.topology import lab_payload

        return lab_payload(Lab.objects.get(pk=self.lab.pk))


class DefaultWebTests(WebFixture):
    """The template forward on the same port and protocol decides; else an exact description."""

    def test_the_template_forward_decides(self):
        self.assertEqual(default_web(self.app.template_id, 4060, "tcp", ""), HTTPS)

    def test_the_template_forward_wins_over_the_description(self):
        self.assertEqual(default_web(self.app.template_id, 4060, "tcp", "HTTP"), HTTPS)

    def test_an_exact_scheme_description_without_template_forward(self):
        self.assertEqual(default_web(self.app.template_id, 8000, "tcp", " http "), HTTP)
        self.assertEqual(default_web(self.app.template_id, 8443, "tcp", "HTTPS"), HTTPS)

    def test_any_other_description_is_not_web(self):
        for description in ("", "SSH", "Web UI", "https admin"):
            self.assertEqual(default_web(self.app.template_id, 8000, "tcp", description), NONE)

    def test_a_template_forward_that_is_not_web_decides_too(self):
        """ "Not a web app" on the template is not overridden by the description (review)."""
        TemplatePortForward.objects.create(
            template=self.templates["linux"], port=9443, protocol="tcp", web=NONE
        )
        self.assertEqual(default_web(self.app.template_id, 9443, "tcp", "HTTPS"), NONE)

    def test_the_template_protocol_counts(self):
        TemplatePortForward.objects.create(
            template=self.templates["linux"], port=80, protocol="udp", web=HTTP
        )
        self.assertEqual(default_web(self.app.template_id, 80, "tcp", ""), NONE)

    def test_udp_is_never_web(self):
        self.assertEqual(default_web(self.app.template_id, 4060, "udp", "HTTPS"), NONE)


class CreationTests(WebFixture):
    """Both writers of new forwards set ``web``: the forwards service and the topology save."""

    def test_a_forward_added_by_the_service_inherits_web(self):
        result = change_forwards(
            self.lab, adds=[NewForward(node=self.app, node_port=4060)], user=self.owner
        )
        self.assertEqual(result.added[0].web, HTTPS)

    def test_a_forward_saved_with_the_topology_inherits_web(self):
        data = payload(
            [
                node(
                    "new-1",
                    "maestro2",
                    "linux",
                    forwards=[forward("new-2", 4060), forward("new-3", 8000, "HTTP")],
                )
            ]
        )
        result = save_topology(self.lab, data, self.owner, None)
        self.assertEqual(PortForward.objects.get(pk=result.ids["new-2"]).web, HTTPS)
        self.assertEqual(PortForward.objects.get(pk=result.ids["new-3"]).web, HTTP)

    def test_a_topology_save_keeps_a_web_set_by_hand(self):
        data = payload([node("new-1", "maestro2", "linux", forwards=[forward("new-2", 9000)])])
        result = save_topology(self.lab, data, self.owner, None)
        rule = PortForward.objects.get(pk=result.ids["new-2"])
        rule.web = HTTP
        rule.save()
        save_topology(self.lab, self._stored(), self.owner, 1)
        rule.refresh_from_db()
        self.assertEqual(rule.web, HTTP)


class KeptWebTests(WebFixture):
    """``web`` survives a template save; a rule moved to another port inherits again."""

    def test_saving_a_template_keeps_web_on_the_ports_it_keeps(self):
        from apps.catalog.services.templates import save_template

        template = self.templates["linux"]
        save_template(
            template,
            images=[template.default_image],
            port_forwards=[
                {"port": 4060, "protocol": "tcp", "description": "Maestro"},
                {"port": 22, "protocol": "tcp", "description": "SSH"},
            ],
            env=[],
            volumes=[],
        )
        webs = dict(template.port_forwards.values_list("port", "web"))
        self.assertEqual(webs, {4060: HTTPS, 22: NONE})

    def test_a_rule_moved_to_another_port_inherits_again(self):
        data = payload([node("new-1", "maestro2", "linux", forwards=[forward("new-2", 22)])])
        result = save_topology(self.lab, data, self.owner, None)
        rule = PortForward.objects.get(pk=result.ids["new-2"])
        self.assertEqual(rule.web, NONE)
        stored = self._stored()
        for item in stored["nodes"]:
            for entry in item.get("forwards", []):
                if entry["id"] == rule.pk:
                    entry["node_port"] = 4060
        save_topology(self.lab, stored, self.owner, 1)
        rule.refresh_from_db()
        self.assertEqual((rule.node_port, rule.web), (4060, HTTPS))


class ChosenWebTests(WebFixture):
    """``web`` given when adding a forward, and changed later (ForwardCrud)."""

    def crud(self):
        """The CRUD of the owner."""
        from apps.labs.services.forward_crud import ForwardCrud

        return ForwardCrud(self.owner)

    def test_a_web_given_wins_over_the_template(self):
        change = self.crud().add(self.lab.pk, {"node": "maestro", "node_port": 4060, "web": "http"})
        self.assertEqual(change.added[0].web, HTTP)

    def test_an_empty_web_inherits(self):
        change = self.crud().add(self.lab.pk, {"node": "maestro", "node_port": 4060, "web": ""})
        self.assertEqual(change.added[0].web, HTTPS)

    def test_a_udp_web_app_is_refused(self):
        from apps.core.errors import Invalid

        with self.assertRaises(Invalid):
            self.crud().add(
                self.lab.pk,
                {"node": "maestro", "node_port": 53, "protocol": "udp", "web": "http"},
            )

    def test_set_web_changes_it_and_records_the_activity(self):
        from apps.operations.models import Operation

        rule = self.crud().add(self.lab.pk, {"node": "maestro", "node_port": 22}).added[0]
        changed = self.crud().set_web(self.lab.pk, rule.pk, "https")
        self.assertEqual(changed.web, HTTPS)
        rule.refresh_from_db()
        self.assertEqual(rule.web, HTTPS)
        last = Operation.objects.filter(lab=self.lab).order_by("-id").first()
        self.assertIn("web app", last.summary.lower())

    def test_set_web_refuses_a_bad_value_and_udp(self):
        from apps.core.errors import Invalid

        rule = self.crud().add(self.lab.pk, {"node": "maestro", "node_port": 22}).added[0]
        with self.assertRaises(Invalid):
            self.crud().set_web(self.lab.pk, rule.pk, "ftp")
        udp = (
            self.crud()
            .add(self.lab.pk, {"node": "maestro", "node_port": 161, "protocol": "udp"})
            .added[0]
        )
        with self.assertRaises(Invalid):
            self.crud().set_web(self.lab.pk, udp.pk, "http")

    def test_set_web_needs_write_access(self):
        from apps.core.errors import Forbidden
        from apps.labs.models import LabShare
        from apps.labs.services.forward_crud import ForwardCrud

        rule = self.crud().add(self.lab.pk, {"node": "maestro", "node_port": 22}).added[0]
        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access="read")
        with self.assertRaises(Forbidden):
            ForwardCrud(reader).set_web(self.lab.pk, rule.pk, "https")


class PayloadWebTests(WebFixture):
    """The topology payload carries ``web``: a duplicate or a studio save keeps it."""

    def test_the_stored_payload_carries_web_and_a_save_keeps_it(self):
        data = payload([node("new-1", "maestro2", "linux", forwards=[forward("new-2", 9000)])])
        result = save_topology(self.lab, data, self.owner, None)
        rule = PortForward.objects.get(pk=result.ids["new-2"])
        rule.web = HTTP
        rule.save()
        stored = self._stored()
        sent = [f for n in stored["nodes"] for f in n["forwards"] if f["id"] == rule.pk][0]
        self.assertEqual(sent["web"], HTTP)
        sent["web"] = HTTPS
        save_topology(self.lab, stored, self.owner, 1)
        rule.refresh_from_db()
        self.assertEqual(rule.web, HTTPS)

    def test_a_duplicate_keeps_web(self):
        from apps.labs.services.duplicate import copy_payload

        data = payload([node("new-1", "maestro2", "linux", forwards=[forward("new-2", 9000)])])
        result = save_topology(self.lab, data, self.owner, None)
        PortForward.objects.filter(pk=result.ids["new-2"]).update(web=HTTP)
        copied = copy_payload(self.lab)
        webs = [f.get("web") for n in copied["nodes"] for f in n["forwards"]]
        self.assertIn(HTTP, webs)

    def test_a_bad_web_is_refused(self):
        from apps.labs.services.topology.payload import PayloadError

        data = payload(
            [node("new-1", "m", "linux", forwards=[{**forward("new-2", 9000), "web": "ftp"}])]
        )
        with self.assertRaises(PayloadError):
            save_topology(self.lab, data, self.owner, None)


class StaleStudioTests(WebFixture):
    """A web change bumps the topology version: an older studio cannot write it back (F1)."""

    def test_set_web_bumps_the_version_and_a_stale_save_conflicts(self):
        """The studio's save with the version it read before the change is refused."""
        from apps.labs.models import Lab
        from apps.labs.services.forward_crud import ForwardCrud
        from apps.labs.services.topology import TopologyConflict

        data = payload([node("new-1", "m2", "linux", forwards=[forward("new-2", 9000)])])
        result = save_topology(self.lab, data, self.owner, None)
        stale = self._stored()
        version = Lab.objects.get(pk=self.lab.pk).topology_version
        ForwardCrud(self.owner).set_web(self.lab.pk, result.ids["new-2"], "https")
        self.assertEqual(Lab.objects.get(pk=self.lab.pk).topology_version, version + 1)
        with self.assertRaises(TopologyConflict):
            save_topology(self.lab, stale, self.owner, version)
        self.assertEqual(PortForward.objects.get(pk=result.ids["new-2"]).web, HTTPS)

    def test_a_udp_web_app_in_the_payload_is_refused(self):
        """The payload refuses http or https on a UDP rule (F2)."""
        from apps.labs.services.topology.payload import PayloadError

        udp = {**forward("new-2", 53, protocol="udp"), "web": "http"}
        with self.assertRaises(PayloadError):
            save_topology(
                self.lab, payload([node("new-1", "m", "linux", forwards=[udp])]), self.owner, None
            )

    def test_a_new_node_carries_the_template_web(self):
        """The defaults of a new node give ``web`` only when the template says http or https."""
        from apps.labs.services.topology.payload import new_node

        forwards = new_node(self.templates["linux"])["forwards"]
        self.assertIn(
            {
                "node_port": 4060,
                "protocol": "tcp",
                "host_port": None,
                "description": "",
                "web": "https",
            },
            forwards,
        )
