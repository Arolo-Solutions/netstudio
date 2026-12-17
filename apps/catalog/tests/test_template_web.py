"""The Web app column of the template forwards: rows, page, export (issue #4)."""

from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

from apps.catalog.forms.rows import PortForwardRows
from apps.catalog.models import TemplatePortForward
from apps.catalog.services.template_crud import template_values
from apps.catalog.services.templates import save_template
from apps.catalog.tests.helpers import form_data
from apps.catalog.tests.test_views import AdminTestCase
from apps.labs.tests.topology_data import make_templates


class TemplateFormWebTests(TestCase):
    """The rows check ``web``; the export carries it; the page posts it."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The Linux template with a web forward on 4060."""
        cls.templates = make_templates()
        TemplatePortForward.objects.create(
            template=cls.templates["linux"], port=4060, protocol="tcp", web="https"
        )

    def test_rows_read_and_check_web(self):
        """http on UDP refused, https kept, a row without web keeps the stored one."""
        data = QueryDict(mutable=True)
        data.setlist("fwd_port", ["4060", "53", "22"])
        data.setlist("fwd_protocol", ["tcp", "udp", "tcp"])
        data.setlist("fwd_description", ["Maestro", "DNS", "SSH"])
        data.setlist("fwd_web", ["https", "http", ""])
        rows = PortForwardRows(data, [])
        self.assertFalse(rows.is_valid())
        self.assertEqual(rows.rows[1].errors["web"], "A UDP port is never a web app.")
        self.assertEqual(rows.cleaned[0]["web"], "https")
        # The SSH row posted no web: it keeps the stored one (no key).
        self.assertEqual(rows.cleaned[-1]["port"], 22)
        self.assertNotIn("web", rows.cleaned[-1])

    def test_the_export_carries_web(self):
        """``template_values`` gives ``web`` with each port forward."""
        values = template_values(self.templates["linux"])
        self.assertIn(
            {"port": 4060, "protocol": "tcp", "description": "", "web": "https"},
            values["port_forwards"],
        )


class SaveTemplateWebTests(TestCase):
    """``save_template``: the ``web`` of a row that carries none."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The Linux template, with 9443/tcp set as not a web app."""
        cls.template = make_templates()["linux"]
        TemplatePortForward.objects.create(
            template=cls.template, port=9443, protocol="tcp", description="HTTPS", web="none"
        )

    def save(self, *rows: dict) -> dict:
        """Save the template with ``rows`` as its forwards; return ``{port: web}``."""
        save_template(self.template, images=[], port_forwards=rows, env=[], volumes=[])
        return dict(self.template.port_forwards.values_list("port", "web"))

    def test_a_new_row_without_web_follows_its_description(self):
        """Exactly "HTTP" or "HTTPS" on TCP is a web app; anything else and UDP are not."""
        webs = self.save(
            {"port": 443, "protocol": "tcp", "description": " https "},
            {"port": 80, "protocol": "tcp", "description": "HTTP"},
            {"port": 8443, "protocol": "tcp", "description": "HTTPS admin"},
            {"port": 4433, "protocol": "udp", "description": "HTTPS"},
        )
        self.assertEqual(webs, {443: "https", 80: "http", 8443: "none", 4433: "none"})

    def test_a_stored_none_is_kept_whatever_the_description(self):
        """The row of a port already stored keeps its ``web``, "none" included."""
        webs = self.save({"port": 9443, "protocol": "tcp", "description": "HTTPS"})
        self.assertEqual(webs, {9443: "none"})

    def test_a_row_that_says_none_is_not_a_web_app(self):
        """An explicit "none" wins over the description."""
        webs = self.save({"port": 443, "protocol": "tcp", "description": "HTTPS", "web": "none"})
        self.assertEqual(webs, {443: "none"})


class TemplatePageWebTests(AdminTestCase):
    """The template page posts the Web app column."""

    def test_the_page_saves_web(self):
        """A new template with an HTTPS web port keeps it."""
        data = form_data(
            fwd_port=["22", "4060"],
            fwd_protocol=["tcp", "tcp"],
            fwd_description=["SSH", "Maestro"],
            fwd_web=["none", "https"],
        )
        self.client.post(reverse("templates:new"), data)
        webs = dict(TemplatePortForward.objects.values_list("port", "web"))
        self.assertEqual(webs, {22: "none", 4060: "https"})

    def test_the_page_shows_the_column(self):
        """The new template page has the Web app header and select."""
        response = self.client.get(reverse("templates:new"))
        self.assertContains(response, "<span>Web app</span>", html=False)
