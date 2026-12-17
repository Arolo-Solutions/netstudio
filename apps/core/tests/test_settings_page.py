"""The Settings page and its REST and MCP twins: administrators only, no secret value."""

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.roles import Role
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.core.tests.test_mixins import make_user
from apps.gateway.models import GatewayState

SENTINEL = "s3cr3t-sentinel-value"


@override_settings(SECRET_KEY=SENTINEL, OIDC_RP_CLIENT_SECRET=SENTINEL, GATEWAY_DOMAIN="lab")
class SettingsPageTests(TestCase):
    """``/settings/``: the groups, the gateway domain, never a secret."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a lab user."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.lab_user = make_user("lab", Role.LAB_USER)

    def test_administrator_reads_the_settings(self):
        """The table holds the gateway domain; the secrets read Set."""
        self.client.force_login(self.admin)
        response = self.client.get(reverse("core:settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1>Settings</h1>", html=True)
        self.assertContains(response, "GATEWAY_DOMAIN")
        self.assertContains(response, "<code>lab</code>", html=True)
        self.assertContains(response, "OIDC_RP_CLIENT_SECRET")
        self.assertNotContains(response, SENTINEL)

    def test_the_error_of_the_gateway_is_shown(self):
        """What Caddy answered to the last routes (``GatewayState.last_error``), escaped."""
        GatewayState.objects.update_or_create(
            pk=1, defaults={"last_error": "Caddy refused the routes (400): <no cert>"}
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("core:settings"))
        self.assertContains(response, 'data-callout="gateway-error"')
        self.assertContains(response, "Caddy refused the routes (400): &lt;no cert&gt;")

    def test_no_callout_without_a_gateway_error(self):
        """Routes loaded: nothing more than the settings."""
        GatewayState.objects.update_or_create(pk=1, defaults={"last_error": ""})
        self.client.force_login(self.admin)
        response = self.client.get(reverse("core:settings"))
        self.assertNotContains(response, 'data-callout="gateway-error"')

    def test_other_roles_are_refused(self):
        """403 for a lab user, the sign-in page for a visitor."""
        self.assertEqual(self.client.get(reverse("core:settings")).status_code, 302)
        self.client.force_login(self.lab_user)
        self.assertEqual(self.client.get(reverse("core:settings")).status_code, 403)

    def test_rest_and_mcp_give_the_page_list(self):
        """``GET /settings`` and ``get_settings``: the same groups, no secret value."""
        rest = ApiClient(make_token(self.admin)).get("settings")
        self.assertEqual(rest.status_code, 200, rest.content)
        tool = McpClient(make_token(self.admin, name="mcp")).tool("get_settings")
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"], rest.json())
        self.assertNotIn(SENTINEL, rest.content.decode())
        rows = {r["name"]: r for g in rest.json()["groups"] for r in g["settings"]}
        self.assertEqual(rows["GATEWAY_DOMAIN"]["value"], "lab")
        self.assertEqual(rows["SECRET_KEY"], {**rows["SECRET_KEY"], "set": True})

    def test_rest_and_mcp_refuse_other_roles(self):
        """403 ``admin_only`` for a lab user."""
        rest = ApiClient(make_token(self.lab_user)).get("settings")
        self.assertEqual(rest.status_code, 403)
        tool = McpClient(make_token(self.lab_user, name="mcp")).tool("get_settings")
        self.assertTrue(tool["isError"])
