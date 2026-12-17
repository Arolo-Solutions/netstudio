"""What NetStudio shows of the gateway for each forward of a lab."""

import tempfile
from pathlib import Path

from django.test import override_settings

from apps.gateway.services.display import lab_gateways
from apps.gateway.services.sync import sync_gateway
from apps.gateway.tests.test_sync import DOMAIN, GatewayFixture
from apps.labs.models import Lab, PortForward


@override_settings(GATEWAY_DOMAIN=DOMAIN)
class LabGatewaysTests(GatewayFixture):
    """Address and state per web forward: published, pending, lab not running, after the
    redeploy, name taken; nothing for a forward that is not web or when the gateway is off."""

    def setUp(self) -> None:
        """A temporary config folder for the syncs."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        ctx = override_settings(GATEWAY_CONFIG_DIR=Path(temporary.name))
        ctx.enable()
        self.addCleanup(ctx.disable)

    def shown(self) -> dict:
        """``{rule pk: (url, state)}`` of the lab."""
        return {
            pk: (g.url, g.state) for pk, g in lab_gateways(Lab.objects.get(pk=self.lab.pk)).items()
        }

    def test_published_once_the_file_is_written(self):
        sync_gateway()
        shown = self.shown()
        self.assertEqual(
            shown[self.https.pk],
            (f"https://atlantic-maestro-{self.lab.pk}.{DOMAIN}", "published"),
        )
        self.assertEqual(shown[self.http.pk][1], "published")

    def test_pending_before_the_file_is_written(self):
        self.assertEqual(self.shown()[self.https.pk][1], "pending")

    def test_no_entry_for_a_forward_that_is_not_web(self):
        self.assertNotIn(self.ssh.pk, self.shown())

    def test_a_stopped_lab_keeps_its_names(self):
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.assertEqual(
            self.shown()[self.https.pk],
            (f"https://atlantic-maestro-{self.lab.pk}.{DOMAIN}", "lab_not_running"),
        )

    def test_a_rule_waiting_for_the_redeploy(self):
        PortForward.objects.filter(pk=self.http.pk).update(status=PortForward.Status.PENDING_ADD)
        url, state = self.shown()[self.http.pk]
        self.assertEqual(state, "after_redeploy")
        self.assertTrue(url.startswith("https://atlantic-maestro-"))

    def test_a_name_taken(self):
        lower = self.maestro.__class__.objects.create(
            lab=self.lab,
            template=self.maestro.template,
            name="atlantic-maestro",
            image_reference="x",
            cpu=1,
            memory_mb=512,
        )
        taken = self.rule(self.lab, lower, 8080, 20070, web="https")
        shown = self.shown()
        # Names given first win: the new node's only port takes the ported name, and the
        # second port of the other node has none left.
        self.assertEqual(
            shown[taken.pk][0], f"https://atlantic-maestro-8080-{self.lab.pk}.{DOMAIN}"
        )
        self.assertEqual(shown[self.http.pk], (None, "name_taken"))

    def test_the_same_names_as_the_file(self):
        sync_gateway()
        from apps.gateway.models import GatewayState

        urls = {url for url, _state in self.shown().values()}
        self.assertEqual(urls, {f"https://{host}" for host in GatewayState.objects.get().hosts})

    def test_nothing_when_the_gateway_is_off(self):
        with override_settings(GATEWAY_DOMAIN=""):
            self.assertEqual(self.shown(), {})

    def test_the_address_after_the_redeploy_leaves_out_the_rules_going(self):
        """A rule pending removal does not keep its name for the address shown after."""
        PortForward.objects.filter(pk=self.https.pk).update(
            status=PortForward.Status.PENDING_REMOVE
        )
        PortForward.objects.filter(pk=self.http.pk).update(status=PortForward.Status.PENDING_ADD)
        url, state = self.shown()[self.http.pk]
        self.assertEqual(
            (url, state), (f"https://atlantic-maestro-{self.lab.pk}.{DOMAIN}", "after_redeploy")
        )

    def test_a_state_row_made_again_is_refilled(self):
        """An unchanged file refills the names of an empty state row."""
        from apps.gateway.models import GatewayState

        sync_gateway()
        GatewayState.objects.filter(pk=1).update(hosts=[])
        self.assertEqual(sync_gateway().state, "unchanged")
        self.assertEqual(self.shown()[self.https.pk][1], "published")

    def test_the_address_a_rule_would_get(self):
        """``address_if_web``: the name the file would give; port 22 is the lowest web port of
        the node once web, so it takes the short name."""
        from apps.gateway.services.display import address_if_web

        self.assertEqual(
            address_if_web(self.ssh), f"https://atlantic-maestro-{self.lab.pk}.{DOMAIN}"
        )
        with override_settings(GATEWAY_DOMAIN=""):
            self.assertEqual(address_if_web(self.ssh), "")

    def test_a_refused_load_shows_not_published(self):
        """Caddy refused the routes: a name not loaded is "refused"."""
        from apps.gateway.models import GatewayState

        GatewayState.objects.filter(pk=1).update(hosts=[], last_error="Caddy refused")
        self.assertEqual(self.shown()[self.https.pk][1], "refused")


@override_settings(GATEWAY_DOMAIN=DOMAIN)
class ToolLinkTests(GatewayFixture):
    """``Open the tool`` of a stack instance: the gateway address once published, else the host
    and port."""

    def setUp(self) -> None:
        """A temporary config folder for the syncs."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        ctx = override_settings(GATEWAY_CONFIG_DIR=Path(temporary.name))
        ctx.enable()
        self.addCleanup(ctx.disable)

    def test_gateway_once_published(self):
        """Before the sync: host and port; after: the gateway address."""
        from apps.labs.services.stacks import tool_link

        rule = PortForward.objects.get(pk=self.https.pk)
        self.assertEqual(tool_link(rule, "h1"), f"https://h1:{rule.host_port}")
        sync_gateway()
        rule = PortForward.objects.get(pk=self.https.pk)
        self.assertEqual(tool_link(rule, "h1"), f"https://atlantic-maestro-{self.lab.pk}.{DOMAIN}")

    def test_host_and_port_while_the_lab_is_stopped(self):
        """A stopped lab has no route: the link stays on the host."""
        sync_gateway()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        rule = PortForward.objects.get(pk=self.https.pk)
        from apps.labs.services.stacks import tool_link

        self.assertEqual(tool_link(rule, "h1"), f"https://h1:{rule.host_port}")

    @override_settings(GATEWAY_DOMAIN="")
    def test_host_and_port_with_the_gateway_off(self):
        """No domain: the host and port, as before."""
        from apps.labs.services.stacks import tool_link

        rule = PortForward.objects.get(pk=self.https.pk)
        self.assertEqual(tool_link(rule, "h1"), f"https://h1:{rule.host_port}")
