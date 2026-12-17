"""The lab gateway in the lab page: Access tab column, web app dialog, add dialog."""

from django.test import override_settings

from apps.labs.models import PortForward
from apps.labs.tests.helpers import HTMX
from apps.labs.tests.test_forwards import ForwardFixture
from apps.labs.tests.test_views import TAB, deploy, messages_of

DOMAIN = "netstudio.example.com"


@override_settings(GATEWAY_DOMAIN=DOMAIN)
class GatewayAccessTabTests(ForwardFixture):
    """The Gateway column: the address and state of each web forward, write actions."""

    def tab(self, user=None):
        """The Access tab, as ``user`` (the owner by default)."""
        self.client.force_login(user or self.owner)
        return self.client.get(f"/labs/{self.lab.pk}/?tab=access", **TAB)

    def publish(self):
        """The lab running and the route of app1 loaded by Caddy."""
        from apps.gateway.models import GatewayState

        deploy(self.lab)
        GatewayState.objects.update_or_create(
            pk=1, defaults={"hosts": [f"app1-{self.lab.pk}.{DOMAIN}"], "last_error": ""}
        )

    def test_a_published_forward_shows_only_its_address(self):
        """The host name as the link, the URL as its target; no state."""
        self.rule(node=self.app, port=443, web="https")
        self.publish()
        response = self.tab()
        self.assertContains(response, "<th>Address</th>", html=False)
        self.assertContains(response, f'href="https://app1-{self.lab.pk}.{DOMAIN}"')
        self.assertContains(response, f">app1-{self.lab.pk}.{DOMAIN}</a>")
        for state in ("Published", "Being published", "Not published"):
            self.assertNotContains(response, state)

    def test_nothing_while_not_published(self):
        """Being published, lab stopped, refused, not web: an empty cell, no copy button."""
        from apps.gateway.models import GatewayState

        self.rule(node=self.app, port=443, web="https")
        self.rule(description="SSH", host_port=20001)
        stopped = self.tab()
        deploy(self.lab)
        pending = self.tab()
        GatewayState.objects.update_or_create(
            pk=1, defaults={"hosts": [], "last_error": "bad snippet line 5"}
        )
        refused = self.tab()
        for response in (stopped, pending, refused):
            self.assertNotContains(response, f"app1-{self.lab.pk}.{DOMAIN}")
            self.assertNotContains(response, "Copy the gateway address")
            for text in ("Not a web app", "works when the lab runs", "bad snippet line 5"):
                self.assertNotContains(response, text)

    def test_ssh_and_netconf_show_their_command(self):
        """The command of the SSH config, with a copy button; NETCONF asks for its subsystem."""
        self.rule(port=22, host_port=20001)
        self.rule(port=830, host_port=20002)
        response = self.tab(self.reader)
        self.assertContains(response, f"ssh spine1-{self.lab.pk}</code>")
        self.assertContains(response, f"ssh spine1-{self.lab.pk}-netconf -s netconf</code>")
        self.assertContains(response, "Copy the ssh command")

    def test_the_toolbar_sentence_is_gone(self):
        """Owner request 2026-11-25: less room on the tab."""
        self.assertNotContains(self.tab(), "Forwards reach each node")

    def test_writers_get_the_web_app_settings(self):
        rule = self.rule(description="SSH")
        self.assertContains(self.tab(), f"/labs/{self.lab.pk}/forwards/{rule.pk}/web")
        self.assertNotContains(self.tab(self.reader), f"/labs/{self.lab.pk}/forwards/{rule.pk}/web")

    def test_readers_can_copy_a_published_address(self):
        self.rule(node=self.app, port=443, web="https")
        self.publish()
        self.assertContains(self.tab(self.reader), "Copy the gateway address")

    def test_no_column_when_the_gateway_is_off(self):
        self.rule(node=self.app, port=443, web="https")
        with override_settings(GATEWAY_DOMAIN=""):
            response = self.tab()
        self.assertNotContains(response, "<th>Gateway</th>", html=False)
        self.assertNotContains(response, "Web app settings")


@override_settings(GATEWAY_DOMAIN=DOMAIN)
class ForwardWebViewTests(ForwardFixture):
    """``/labs/<id>/forwards/<id>/web``: the dialog, the save, the refusals."""

    def url(self, rule) -> str:
        """The dialog URL of ``rule``."""
        return f"/labs/{self.lab.pk}/forwards/{rule.pk}/web"

    def test_the_dialog_offers_the_three_choices(self):
        rule = self.rule(node=self.app, port=8080)
        self.client.force_login(self.owner)
        response = self.client.get(self.url(rule), **HTMX)
        self.assertTemplateUsed(response, "lab/forward_web_modal.html")
        for text in ("Not a web app", "HTTP", "HTTPS", f"https://app1-{self.lab.pk}.{DOMAIN}"):
            self.assertContains(response, text)

    def test_outside_htmx_the_access_tab(self):
        rule = self.rule(node=self.app, port=8080)
        self.client.force_login(self.owner)
        response = self.client.get(self.url(rule))
        self.assertRedirects(
            response, f"/labs/{self.lab.pk}/?tab=access", fetch_redirect_response=False
        )

    def test_save_sets_web_and_comes_back_with_a_toast(self):
        rule = self.rule(node=self.app, port=8080)
        self.client.force_login(self.owner)
        response = self.client.post(self.url(rule), {"web": "http"}, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertIn("HX-Redirect", response.headers)
        rule.refresh_from_db()
        self.assertEqual(rule.web, PortForward.Web.HTTP)
        self.assertTrue(any("Web app of" in m for m in messages_of(response)))

    def test_a_second_web_port_shows_its_own_address(self):
        """The dialog shows the name the routes file will use: the port for a second web port."""
        self.rule(node=self.app, port=443, web="https", host_port=20001)
        rule = self.rule(node=self.app, port=8080, host_port=20002)
        self.client.force_login(self.owner)
        response = self.client.get(self.url(rule), **HTMX)
        self.assertContains(response, f"https://app1-8080-{self.lab.pk}.{DOMAIN}")

    def test_a_udp_rule_has_no_choice(self):
        """A UDP rule opened by its URL says why and offers no Save."""
        rule = self.rule(node=self.app, port=161, protocol="udp")
        self.client.force_login(self.owner)
        response = self.client.get(self.url(rule), **HTMX)
        self.assertContains(response, "never a web app")
        self.assertNotContains(response, 'type="submit"')

    def test_a_post_outside_htmx_goes_back_to_the_tab(self):
        """Without HTMX the save redirects to the Access tab with a message."""
        rule = self.rule(node=self.app, port=8080)
        self.client.force_login(self.owner)
        response = self.client.post(self.url(rule), {"web": "http"})
        self.assertEqual(response.status_code, 302)
        rule.refresh_from_db()
        self.assertEqual(rule.web, "http")

    def test_a_udp_rule_comes_back_with_the_reason(self):
        rule = self.rule(node=self.app, port=161, protocol="udp")
        self.client.force_login(self.owner)
        response = self.client.post(self.url(rule), {"web": "http"}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "never a web app", status_code=422)

    def test_a_reader_cannot(self):
        rule = self.rule(node=self.app, port=8080)
        self.client.force_login(self.reader)
        response = self.client.post(self.url(rule), {"web": "http"}, **HTMX)
        self.assertEqual(response.status_code, 403)
        rule.refresh_from_db()
        self.assertEqual(rule.web, PortForward.Web.NONE)


@override_settings(GATEWAY_DOMAIN=DOMAIN)
class AddDialogWebTests(ForwardFixture):
    """The add dialog has a Web app field when the gateway is on."""

    def test_the_field_and_its_effect(self):
        self.client.force_login(self.owner)
        response = self.client.get(f"/labs/{self.lab.pk}/forwards/add", **HTMX)
        self.assertContains(response, "From the template")
        response = self.client.post(
            f"/labs/{self.lab.pk}/forwards/add",
            {"node": self.app.pk, "protocol": "tcp", "node_port": 3000, "web": "http"},
            **HTMX,
        )
        self.assertIn("HX-Redirect", response.headers)
        self.assertEqual(PortForward.objects.get(node=self.app, node_port=3000).web, "http")

    def test_no_field_when_the_gateway_is_off(self):
        self.client.force_login(self.owner)
        with override_settings(GATEWAY_DOMAIN=""):
            response = self.client.get(f"/labs/{self.lab.pk}/forwards/add", **HTMX)
        self.assertNotContains(response, "From the template")
