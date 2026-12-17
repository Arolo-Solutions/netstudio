"""The template form filled from the kind and the category.

The rules (``apps.catalog.services.template_refill``, ported from the page script tests) and the
view that sends the fields back (``templates:refill``), through htmx and as a full page.
"""

from django.test import SimpleTestCase
from django.urls import reverse

from apps.catalog.models import Template
from apps.catalog.services.template_refill import (
    CategoryChange,
    category_change,
    from_kind,
    kind_change,
    kind_marks,
    refill,
)
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.test_views import HTMX, AdminTestCase

KINDS = {
    "nokia_srlinux": {
        "vendor": "Nokia",
        "category": "router",
        "if_pattern": "e1-{n}",
        "if_start": 1,
        "clab_type": "ixr-d2l",
        "config_extraction": True,
    },
    "cisco_xrd": {
        "vendor": "Cisco",
        "category": "router",
        "if_pattern": "Gi0-0-0-{n}",
        "if_start": 0,
        "clab_type": "",
        "config_extraction": False,
    },
    "linux": {"category": "app", "if_pattern": "eth{n}", "config_extraction": False},
}
SSH = [{"service": "ssh", "port": 22, "protocol": "tcp", "default_on": True, "enable": ""}]
CATEGORIES = {
    "": {"netmap_type": "router", "services": SSH, "config_extraction": True},
    "router": {"netmap_type": "router", "services": SSH, "config_extraction": True},
    "firewall": {"netmap_type": "firewall", "services": SSH, "config_extraction": True},
    "app": {"netmap_type": "server", "services": [], "config_extraction": False},
}
SSH_ROW = [{"service": "ssh", "port": "22", "protocol": "tcp", "default_on": "yes", "enable": ""}]


class KindChangeTests(SimpleTestCase):
    """The fields a kind fills, and the "kind" marks."""

    def test_a_new_template_takes_every_value_of_the_kind(self) -> None:
        current = {
            "vendor": "",
            "if_pattern": "",
            "if_start": "1",
            "clab_type": "",
            "config_extraction": True,
        }
        self.assertEqual(
            kind_change(KINDS, "", "nokia_srlinux", current, set(), True),
            {
                "vendor": "Nokia",
                "category": "router",
                "if_pattern": "e1-{n}",
                "clab_type": "ixr-d2l",
            },
        )

    def test_a_value_the_user_changed_is_kept_when_another_kind_is_picked(self) -> None:
        current = {
            "vendor": "Nokia",
            "category": "router",
            "if_pattern": "e1-{n}",
            "if_start": "1",
            "clab_type": "ixr-d3l",
            "config_extraction": True,
        }
        self.assertEqual(
            kind_change(KINDS, "nokia_srlinux", "cisco_xrd", current, {"clab_type"}, True),
            {
                "vendor": "Cisco",
                "if_pattern": "Gi0-0-0-{n}",
                "if_start": 0,
                "config_extraction": False,
            },
        )

    def test_a_saved_template_moves_only_the_values_of_the_previous_kind_and_empty_ones(
        self,
    ) -> None:
        current = {
            "vendor": "My vendor",
            "category": "router",
            "if_pattern": "e1-{n}",
            "if_start": "1",
            "clab_type": "",
            "config_extraction": True,
        }
        self.assertEqual(
            kind_change(KINDS, "nokia_srlinux", "cisco_xrd", current, set(), False),
            {"if_pattern": "Gi0-0-0-{n}", "if_start": 0, "config_extraction": False},
        )

    def test_an_unknown_kind_changes_nothing(self) -> None:
        self.assertEqual(
            kind_change(KINDS, "nokia_srlinux", "other", {"vendor": "Nokia"}, set(), True), {}
        )

    def test_the_kind_marks_name_the_fields_equal_to_the_kind(self) -> None:
        current = {
            "vendor": "Nokia",
            "category": "router",
            "if_pattern": "e1-{n}",
            "if_start": "1",
            "clab_type": "x",
            "config_extraction": True,
        }
        self.assertEqual(
            from_kind(KINDS, "nokia_srlinux", current),
            ["vendor", "category", "if_pattern", "if_start", "config_extraction"],
        )
        self.assertEqual(
            kind_marks(KINDS, "nokia_srlinux", current, {"vendor"}),
            {"category", "if_pattern", "if_start", "config_extraction"},
        )


class CategoryChangeTests(SimpleTestCase):
    """The icon, services and extraction a category moves."""

    def test_new_template_set_to_app_drops_22_tcp_and_takes_the_server_icon(self) -> None:
        self.assertEqual(
            category_change(CATEGORIES, "", "app", "router", SSH_ROW),
            CategoryChange(icon="server", services=[], extraction=False),
        )

    def test_app_back_to_router_proposes_22_tcp_again(self) -> None:
        self.assertEqual(
            category_change(CATEGORIES, "app", "router", "server", []),
            CategoryChange(icon="router", services=SSH, extraction=True),
        )

    def test_router_to_firewall_changes_the_icon_and_keeps_the_services(self) -> None:
        self.assertEqual(
            category_change(CATEGORIES, "router", "firewall", "router", SSH_ROW),
            CategoryChange(icon="firewall"),
        )

    def test_an_icon_or_services_the_user_changed_are_kept(self) -> None:
        custom = [{"service": "api", "port": "3000", "protocol": "tcp", "default_on": "yes"}]
        self.assertEqual(
            category_change(CATEGORIES, "", "app", "switch", custom),
            CategoryChange(extraction=False),
        )

    def test_services_with_typed_commands_or_unticked_are_kept(self) -> None:
        """SSH unticked or with commands typed is a change of the user: App keeps it."""
        for change in ({"default_on": "no"}, {"enable": "ssh server on"}):
            rows = [{**SSH_ROW[0], **change}]
            self.assertEqual(
                category_change(CATEGORIES, "router", "app", "router", rows),
                CategoryChange(icon="server", extraction=False),
            )

    def test_an_unknown_category_changes_nothing(self) -> None:
        self.assertEqual(
            category_change(CATEGORIES, "router", "other", "router", SSH_ROW), CategoryChange()
        )

    def test_app_turns_extraction_off_even_when_the_user_had_it_on(self) -> None:
        self.assertIs(
            category_change(CATEGORIES, "firewall", "app", "firewall", SSH_ROW).extraction, False
        )


class RefillTests(SimpleTestCase):
    """A kind or category change as a whole: values, note and blocks to swap."""

    def _refill(self, **kwargs):
        args = {
            "kinds": KINDS,
            "categories": CATEGORIES,
            "kind_before": "",
            "kind": "",
            "category_before": "",
            "current": {"category": "", "netmap_type": "router", "config_extraction": True},
            "services": SSH_ROW,
            "touched": set(),
            "is_new": True,
        }
        return refill(**{**args, **kwargs})

    def test_a_kind_that_moves_the_category_moves_its_icon_and_services(self) -> None:
        result = self._refill(kind="linux")
        self.assertEqual(
            result.values,
            {
                "category": "app",
                "if_pattern": "eth{n}",
                "config_extraction": False,
                "netmap_type": "server",
            },
        )
        self.assertEqual(result.services, [])
        self.assertEqual(
            result.note,
            "3 values filled from linux. A value you change is kept if you pick another kind.",
        )
        self.assertEqual(
            result.blocks,
            {
                "state",
                "note",
                "category",
                "if_pattern",
                "config_extraction",
                "netmap_type",
                "services",
            },
        )

    def test_nothing_to_fill(self) -> None:
        current = {"category": "app", "if_pattern": "eth{n}", "config_extraction": False}
        result = self._refill(kind="linux", category_before="app", current=current)
        self.assertEqual(result.values, {})
        self.assertEqual(
            result.note, "Nothing to fill from linux: the fields already hold its values or yours."
        )

    def test_a_category_change_keeps_the_note_and_the_kind_fields(self) -> None:
        current = {"category": "firewall", "netmap_type": "router", "config_extraction": True}
        result = self._refill(kind="nokia_srlinux", kind_before="nokia_srlinux", current=current)
        self.assertEqual(result.values, {"netmap_type": "firewall"})
        self.assertIsNone(result.services)
        self.assertEqual(result.blocks, {"state", "netmap_type", "config_extraction", "services"})

    def test_a_touched_category_is_not_moved_by_the_kind(self) -> None:
        current = {"category": "firewall", "netmap_type": "firewall", "config_extraction": True}
        result = self._refill(
            kind="linux", category_before="firewall", current=current, touched={"category"}
        )
        self.assertNotIn("category", result.values)
        self.assertIsNone(result.services)


class KindIconTests(SimpleTestCase):
    """Leaving the only kind that sets an icon gives the icon back to the category."""

    KINDS_WITH_ICON = {
        **KINDS,
        "generic_vm": {"category": "router", "netmap_type": "server", "if_max": 16},
        "fortinet_fortigate": {"category": "firewall", "if_max": 10},
    }

    def _refill(self, **kwargs):
        args = {
            "kinds": self.KINDS_WITH_ICON,
            "categories": CATEGORIES,
            "kind_before": "generic_vm",
            "kind": "nokia_srlinux",
            "category_before": "router",
            "current": {"category": "router", "netmap_type": "server", "if_max": 16},
            "services": SSH_ROW,
            "touched": set(),
            "is_new": True,
        }
        return refill(**{**args, **kwargs})

    def test_a_kind_without_icon_takes_the_icon_of_the_category(self) -> None:
        result = self._refill()
        self.assertEqual(result.values["netmap_type"], "router")
        self.assertIn("netmap_type", result.blocks)

    def test_a_saved_template_takes_the_icon_of_the_category_too(self) -> None:
        self.assertEqual(self._refill(is_new=False).values["netmap_type"], "router")

    def test_the_icon_follows_the_category_the_new_kind_moves_to(self) -> None:
        result = self._refill(kind="fortinet_fortigate")
        self.assertEqual(result.values["category"], "firewall")
        self.assertEqual(result.values["netmap_type"], "firewall")

    def test_the_icon_follows_a_category_the_user_picked(self) -> None:
        current = {"category": "firewall", "netmap_type": "server", "if_max": 16}
        result = self._refill(category_before="firewall", current=current, touched={"category"})
        self.assertNotIn("category", result.values)
        self.assertEqual(result.values["netmap_type"], "firewall")

    def test_a_kind_moving_to_app_keeps_the_server_icon(self) -> None:
        result = self._refill(kind="linux")
        self.assertEqual(result.values["category"], "app")
        self.assertEqual(result.values.get("netmap_type", "server"), "server")

    def test_an_icon_the_user_picked_is_kept(self) -> None:
        result = self._refill(touched={"netmap_type"})
        self.assertNotIn("netmap_type", result.values)
        current = {"category": "router", "netmap_type": "server", "if_max": 16}
        picked = self._refill(current={**current, "netmap_type": "firewall"})
        self.assertNotIn("netmap_type", picked.values)

    def test_an_unknown_kind_keeps_the_icon(self) -> None:
        self.assertNotIn("netmap_type", self._refill(kind="unknown").values)

    def test_a_switch_between_kinds_without_icon_keeps_the_icon(self) -> None:
        current = {"category": "router", "netmap_type": "server", "if_max": 16}
        result = self._refill(kind_before="nokia_srlinux", kind="cisco_xrd", current=current)
        self.assertNotIn("netmap_type", result.values)


def new_form(**overrides) -> dict:
    """What the empty New template page posts, plus ``overrides``."""
    data = {
        "name": "",
        "vendor": "",
        "category": "",
        "netmap_type": "router",
        "kind": "",
        "default_image": "",
        "if_pattern": "",
        "if_start": "1",
        "if_max": "",
        "cpu": "",
        "memory_gb": "",
        "config_extraction": "on",
        "svc_service": ["ssh"],
        "svc_port": ["22"],
        "svc_protocol": ["tcp"],
        "svc_default_on": ["yes"],
        "svc_enable": [""],
        "kind_before": "",
        "category_before": "",
        "touched": "",
    }
    data.update(overrides)
    return data


class RefillViewTests(AdminTestCase):
    """``templates:refill``: the fields filled, swapped out of band, nothing saved."""

    URL = reverse("templates:refill")

    def test_htmx_kind_fills_the_fields_with_marks_and_note(self) -> None:
        response = self.client.post(self.URL, new_form(kind="nokia_srlinux"), **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Vary"], "HX-Request, Cookie")
        self.assertTemplateUsed(response, "template/partials/form_fields.html")
        self.assertTemplateNotUsed(response, "template/form.html")
        self.assertContains(response, 'id="f-vendor" hx-swap-oob="true"')
        self.assertContains(response, 'name="vendor" value="Nokia"')
        self.assertContains(response, 'name="clab_type" value="ixr-d2l"')
        self.assertContains(response, 'value="ghcr.io/nokia/srlinux:25.7.1" selected')
        self.assertContains(response, '<option value="router" selected>Router</option>')
        self.assertIn("vendor", response.context["marks"])
        self.assertContains(response, 'class="ct-kind-mark"')
        self.assertContains(response, "values filled from nokia_srlinux")
        self.assertContains(response, 'id="kind-note" aria-live="polite" hx-swap-oob="innerHTML"')
        self.assertContains(response, 'name="kind_before" value="nokia_srlinux"')
        self.assertContains(response, 'name="category_before" value="router"')
        self.assertNotContains(response, 'id="f-name" hx-swap-oob')
        self.assertNotContains(response, "was not saved")
        self.assertFalse(Template.objects.exists())

    def test_a_field_the_user_changed_is_kept(self) -> None:
        data = new_form(kind="nokia_srlinux", vendor="Mine", touched="vendor")
        response = self.client.post(self.URL, data, **HTMX)
        self.assertContains(response, 'name="vendor" value="Mine"')
        self.assertNotIn("vendor", response.context["marks"])
        self.assertIn("if_pattern", response.context["marks"])

    def test_htmx_category_app_moves_icon_services_and_extraction(self) -> None:
        response = self.client.post(self.URL, new_form(category="app"), **HTMX)
        self.assertContains(response, 'id="svc-rows" hx-swap-oob="true"></div>')
        self.assertContains(response, '<option value="server" selected>')
        self.assertContains(response, 'id="f-config_extraction" hx-swap-oob="true"')
        self.assertContains(response, 'name="config_extraction" class="form-check-input" disabled')
        self.assertNotContains(response, 'id="f-category" hx-swap-oob')
        self.assertNotContains(response, 'hx-swap-oob="innerHTML"')
        self.assertContains(response, 'name="category_before" value="app"')

    def test_leaving_app_turns_extraction_back_on_and_proposes_ssh(self) -> None:
        data = new_form(
            category="router",
            category_before="app",
            netmap_type="server",
            svc_service=[],
            svc_port=[],
            svc_protocol=[],
            svc_default_on=[],
            svc_enable=[],
        )
        data.pop("config_extraction")
        response = self.client.post(self.URL, data, **HTMX)
        self.assertContains(response, 'name="svc_port" value="22"')
        self.assertContains(response, '<option value="router" selected>')
        self.assertRegex(
            response.content.decode(),
            r'<input type="checkbox" name="config_extraction"[^>]* checked',
        )
        self.assertNotRegex(
            response.content.decode(),
            r'<input type="checkbox" name="config_extraction"[^>]* disabled',
        )

    def test_generic_vm_on_a_new_form_fills_interfaces_icon_and_no_extraction(self) -> None:
        response = self.client.post(self.URL, new_form(kind="generic_vm"), **HTMX)
        self.assertContains(response, 'name="if_max" value="16"')
        self.assertContains(response, '<option value="server" selected>')
        self.assertIn("netmap_type", response.context["marks"])
        self.assertContains(response, 'name="config_extraction" class="form-check-input" disabled')
        self.assertContains(response, "Off for apps and for the linux and generic_vm kinds.")

    def test_routeros_to_generic_vm_replaces_the_31_interfaces(self) -> None:
        data = new_form(
            kind="generic_vm",
            kind_before="mikrotik_ros",
            category="router",
            category_before="router",
            vendor="MikroTik",
            if_pattern="eth{n}",
            if_max="31",
            cpu="1",
            memory_gb="0.5",
        )
        response = self.client.post(self.URL, data, **HTMX)
        self.assertContains(response, 'name="if_max" value="16"')
        self.assertContains(response, 'name="vendor" value="Canonical"')
        self.assertContains(response, '<option value="server" selected>')

    def _generic_vm_to_routeros(self, **overrides) -> dict:
        """The form showing the generic_vm values, posted after picking ``mikrotik_ros``."""
        return new_form(
            kind="mikrotik_ros",
            kind_before="generic_vm",
            category="router",
            category_before="router",
            netmap_type="server",
            vendor="Canonical",
            if_pattern="eth{n}",
            if_max="16",
            cpu="2",
            memory_gb="4",
            **overrides,
        )

    def test_generic_vm_to_routeros_gives_back_the_router_icon(self) -> None:
        response = self.client.post(self.URL, self._generic_vm_to_routeros(), **HTMX)
        self.assertContains(response, 'name="if_max" value="31"')
        self.assertEqual(response.context["form"]["netmap_type"].value(), "router")
        self.assertContains(response, 'id="f-netmap_type" hx-swap-oob="true"')

    def test_generic_vm_to_routeros_keeps_an_icon_the_user_picked(self) -> None:
        data = self._generic_vm_to_routeros(touched="netmap_type")
        response = self.client.post(self.URL, data, **HTMX)
        self.assertContains(response, 'name="if_max" value="31"')
        self.assertEqual(response.context["form"]["netmap_type"].value(), "server")

    def test_saved_generic_vm_to_routeros_gives_back_the_router_icon(self) -> None:
        template = make_template(
            name="Ubuntu VM",
            kind=Template.Kind.GENERIC_VM,
            netmap_type=Template.NetmapType.SERVER,
            if_max=16,
        )
        url = reverse("templates:refill", args=[template.pk])
        data = self._generic_vm_to_routeros(name=template.name)
        response = self.client.post(url, data, **HTMX)
        self.assertEqual(response.context["form"]["netmap_type"].value(), "router")
        self.assertEqual(Template.objects.get(pk=template.pk).netmap_type, "server")

    def test_plain_post_shows_the_whole_page_filled(self) -> None:
        response = self.client.post(self.URL, new_form(kind="nokia_srlinux"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "template/form.html")
        self.assertContains(response, "<h1>New template</h1>")
        self.assertContains(response, 'name="vendor" value="Nokia"')
        self.assertFalse(Template.objects.exists())

    def test_get_goes_back_to_the_form(self) -> None:
        self.assertRedirects(self.client.get(self.URL), reverse("templates:new"))

    def test_saved_template_keeps_a_value_that_is_not_the_previous_kind(self) -> None:
        template = make_template(vendor="My vendor")
        url = reverse("templates:refill", args=[template.pk])
        data = new_form(
            name=template.name,
            vendor="My vendor",
            category="router",
            kind="cisco_xrd",
            kind_before="nokia_srlinux",
            category_before="router",
            if_pattern="e1-{n}",
        )
        response = self.client.post(url, data, **HTMX)
        self.assertContains(response, 'name="vendor" value="My vendor"')
        self.assertContains(response, 'name="if_pattern" value="Gi0-0-0-{n}"')
        self.assertEqual(Template.objects.get(pk=template.pk).kind, "nokia_srlinux")

    def test_touched_is_kept_on_a_refused_save(self) -> None:
        response = self.client.post(
            reverse("templates:new"), new_form(kind="linux", touched="vendor,cpu")
        )
        self.assertEqual(response.status_code, 422)
        self.assertRegex(
            response.content.decode(), r'name="touched" value="(vendor,cpu|cpu,vendor)"'
        )
