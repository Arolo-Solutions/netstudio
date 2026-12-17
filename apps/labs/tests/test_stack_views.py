"""Pages of a lab with a stack instance.

The studio palette offers the stacks; the map draws an instance as one collapsed group whose
click opens the instance panel (members, states, tool address, login, Terminal and Restart);
the Nodes tab groups the members under their instance; the Access tab lists the tool address
first.
"""

import json

from django.test import TestCase
from django.urls import reverse

from apps.labs.models import LabStack
from apps.labs.services.lab_packs import lab_packs
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import HTMX, make_host, make_lab, make_user
from apps.labs.tests.test_stacks import make_stack, stack_nodes, with_stack
from apps.labs.tests.topology_data import make_templates, node


class StackPagesTests(TestCase):
    """A lab with a router and one instance ``tool1`` (members ``tool1`` and ``tool1-db``)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Templates, owner, lab, stack, saved topology."""
        make_templates()
        cls.owner = make_user("ana")
        cls.lab = make_lab(cls.owner, make_host(), name="lab1")
        cls.stack = make_stack()
        nodes = [node("new-2", "r1"), *stack_nodes(cls.stack, "new-1", "tool1")]
        instances = [{"id": "new-1", "stack": cls.stack.slug, "name": "tool1"}]
        router_forward = {"id": "new-90", "node_port": 22, "protocol": "tcp", "host_port": None}
        nodes[0]["forwards"] = [router_forward | {"description": "SSH"}]
        save_topology(cls.lab, with_stack(nodes, instances), cls.owner, None)
        cls.instance = LabStack.objects.get(lab=cls.lab)
        cls.group = f"stack-{cls.instance.pk}"

    def setUp(self) -> None:
        """Signed in as the owner."""
        self.client.force_login(self.owner)

    def test_map_json_has_a_collapsed_group(self) -> None:
        """One group per instance with its member devices, collapsed, named after it."""
        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        (group,) = data["groups"]
        members = {n.name: f"node-{n.pk}" for n in self.instance.members.all()}
        self.assertEqual(group["id"], self.group)
        self.assertEqual(group["name"], "tool1")
        self.assertEqual(set(group["devices"]), set(members.values()))
        self.assertTrue(group["collapsed"])
        self.assertTrue(group["collapsible"])
        self.assertEqual(group["icon"], f"stack-{self.instance.stack.logo}")

    def test_the_group_has_the_worst_status_of_its_members(self) -> None:
        """map.json and map-state.json give the folded instance the worst status of its members:
        unknown while the lab is not deployed."""
        from apps.labs.services.netmap import group_status

        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        self.assertEqual(data["groups"][0]["status"], "unknown")
        state = self.client.get(reverse("labs:map-state", args=[self.lab.pk])).json()
        self.assertEqual(state["groups"], [{"id": self.group, "status": "unknown"}])
        self.assertEqual(group_status(["up", "booting", "maintenance"]), "booting")
        self.assertEqual(group_status(["up", "down", "booting"]), "down")
        self.assertEqual(group_status(["up", "maintenance", "unknown"]), "maintenance")
        self.assertEqual(group_status(["up", "unknown"]), "unknown")
        self.assertEqual(group_status(["up", "up"]), "up")

    def test_member_icons_draw_the_devices(self) -> None:
        """A member with an icon is drawn with it, the others with the icon of their template."""
        members = self.stack.members
        members[1]["icon"] = "database"
        self.stack.save(update_fields=["members"])
        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        types = {d["name"]: d["type"] for d in data["devices"] if d["name"].startswith("tool1")}
        db = next(m["key"] for m in members if m["icon"] == "database")
        self.assertEqual(types[f"tool1-{db}"], "stack-database")
        main = self.instance.members.get(name="tool1")
        self.assertEqual(types["tool1"], main.template.netmap_type)

    def test_web_member_hover_shows_the_stack_vendor(self) -> None:
        """The web member shows the vendor of its stack, the others the one of their template."""
        self.stack.vendor = "Arolo"
        self.stack.save(update_fields=["vendor"])
        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        vendors = {d["name"]: d["vendor"] for d in data["devices"] if d["name"].startswith("tool1")}
        self.assertEqual(vendors["tool1"], "Arolo")
        self.assertNotEqual(vendors["tool1-db"], "Arolo")

    def test_instance_panel(self) -> None:
        """Members with their state, the tool address, the login, Expand; the actions of a
        member are in its own panel."""
        url = reverse("labs:map-panel", args=[self.lab.pk])
        response = self.client.get(url, {"group": self.group}, **HTMX)
        self.assertContains(response, "Stack · Tool")
        self.assertContains(response, 'data-member="tool"')
        self.assertContains(response, 'data-member="db"')
        tool = self.lab.port_forwards.get(node__name="tool1")
        address = f"https://{self.lab.host.shown_address}:{tool.host_port}"
        # Open only, the address itself is in the Nodes tab.
        self.assertContains(response, f'href="{address}"')
        self.assertContains(response, 'data-action="map-open-tool"')
        self.assertNotContains(response, f'data-copy="{address}"')
        self.assertContains(response, 'data-copy="pw"')
        self.assertNotContains(response, 'data-action="terminal"')
        self.assertContains(response, f'data-map-expand="{self.group}"')
        # A member opens its panel and unfolds the stack on the map (labmap.js).
        self.assertContains(response, f'data-map-member-of="{self.group}"', count=2)
        member = self.instance.members.get(name="tool1")
        node = self.client.get(url, {"device": f"node-{member.pk}"}, **HTMX)
        self.assertContains(node, 'data-action="terminal"')
        self.assertContains(node, f"?group={self.group}")  # back to the stack panel
        # The same panel from the NetMap event, as the htmx option would send it.
        detail = json.dumps({"group": {"id": self.group}})
        response = self.client.get(url, {"event": "group:click", "detail": detail}, **HTMX)
        self.assertContains(response, 'data-member="db"')

    def test_unknown_group_is_404(self) -> None:
        """A group of another lab or a bad id answers 404."""
        url = reverse("labs:map-panel", args=[self.lab.pk])
        self.assertEqual(self.client.get(url, {"group": "stack-999999"}, **HTMX).status_code, 404)
        self.assertEqual(self.client.get(url, {"group": "node-1"}, **HTMX).status_code, 404)

    def test_nodes_tab_groups_members(self) -> None:
        """Plain nodes first, then the instance header row and its members."""
        url = reverse("labs:detail", args=[self.lab.pk])
        response = self.client.get(url, {"tab": "nodes"}, **HTMX)
        text = response.content.decode()
        self.assertIn('data-stack="tool1"', text)
        self.assertLess(text.index("<b>r1</b>"), text.index('data-stack="tool1"'))
        self.assertLess(text.index('data-stack="tool1"'), text.index("<b>tool1-db</b>"))

    def test_access_tab_lists_the_tool_first(self) -> None:
        """The forward of the web member comes before the router SSH."""
        url = reverse("labs:detail", args=[self.lab.pk])
        text = self.client.get(url, {"tab": "access"}, **HTMX).content.decode()
        self.assertLess(text.index("<b>tool1</b>"), text.index("<b>r1</b>"))

    def test_studio_palette_offers_stacks(self) -> None:
        """The palette has a Stacks group; the page embeds the stacks for the drop."""
        response = self.client.get(reverse("labs:studio", args=[self.lab.pk]))
        self.assertContains(response, 'data-stack="tool"')
        self.assertContains(response, 'id="studio-stacks"')
        self.assertContains(response, "Prelude Collector")
        secret = self.instance.get_secrets()["db_password"]
        self.assertNotContains(response, secret)


class LabPacksStudioTests(StackPagesTests):
    """The packs of the lab seen from the studio: the instance panel shows what the
    instance receives."""

    def setUp(self) -> None:
        """Two packs; the stack applies the first by default."""
        super().setUp()
        from apps.catalog.services import packs
        from apps.catalog.tests.test_packs import make_pack

        self.first, self.second = make_pack("First"), make_pack("Second")
        packs.set_stack_packs(self.stack, [self.first.pk])

    def payload(self) -> dict:
        """The topology payload of the lab."""
        from apps.labs.services.topology import lab_payload

        return lab_payload(self.lab)

    def drop(self, element: str, name: str, start: int, **extra) -> None:
        """Save the topology with one more instance of the stack."""
        data = self.payload()
        data["nodes"] += stack_nodes(self.stack, element, name, start=start)
        data["stacks"].append({"id": element, "stack": self.stack.slug, "name": name, **extra})
        save_topology(self.lab, data, self.owner, data["expected_version"])

    def test_the_payload_has_no_packs_and_old_ones_are_ignored(self) -> None:
        """``packs`` of an instance (from an older studio) is ignored: the lab holds the packs."""
        self.assertNotIn("packs", self.payload()["stacks"][0])
        data = self.payload()
        data["stacks"][0]["packs"] = [self.second.pk]
        save_topology(self.lab, data, self.owner, data["expected_version"])
        self.assertEqual(lab_packs(self.lab), [])

    def test_studio_page_draws_the_lab_packs(self) -> None:
        """The studio page holds the Packs group of the lab, drawn by the server, with the
        Packs tab link; the stacks carry no packs."""
        from apps.labs.services import lab_packs as lp

        lp.set_packs(self.lab, [self.second.pk])
        response = self.client.get(reverse("labs:studio", args=[self.lab.pk]))
        self.assertContains(response, 'data-packs-box="lab"')
        self.assertContains(response, 'id="st-packs-park"')
        self.assertNotContains(response, 'id="studio-packs"')
        self.assertContains(response, f'data-pack-row="{self.second.pk}"')
        self.assertContains(response, "?tab=packs")
        stacks = response.context["studio_stacks"]
        self.assertNotIn("packs", next(s for s in stacks if s["slug"] == self.stack.slug))

    def test_nodes_tab_opens_the_tool_in_a_new_tab(self) -> None:
        """The web address of an instance opens in a new tab, a button copies it (review
        2026-11-09)."""
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]), {"tab": "nodes"})
        self.assertContains(page, 'target="_blank" rel="noopener"')
        self.assertContains(page, "data-tool-link")
        self.assertContains(page, 'aria-label="Copy https://')

    def test_change_the_login_of_an_instance(self) -> None:
        """The Nodes tab shows the login of the stack, a click copies the password, a pencil
        changes it for this instance; it replaces the stack login there and on the map, empty
        goes back."""
        from apps.operations.models import Operation

        self.stack.login = {"username": "admin", "password": "default-pw"}
        self.stack.save(update_fields=["login"])
        url = reverse("labs:stack-login", args=[self.lab.pk, self.instance.pk])
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]), {"tab": "nodes"})
        self.assertContains(tab, 'data-copy="admin"')
        self.assertContains(tab, 'data-copy="default-pw"')
        self.assertContains(tab, f'hx-get="{url}"')
        dialog = self.client.get(url, **HTMX)
        self.assertContains(dialog, 'id="m-stack-login"')
        response = self.client.post(url, {"username": "admin", "password": "new-pw"}, **HTMX)
        self.assertEqual(response.status_code, 204)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.login_hint, "admin / new-pw")
        self.assertNotIn("new-pw", self.instance.login_password_encrypted)
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]), {"tab": "nodes"})
        self.assertContains(tab, 'data-copy="new-pw"')
        panel = self.client.get(
            reverse("labs:map-panel", args=[self.lab.pk]), {"group": self.group}, **HTMX
        )
        self.assertContains(panel, 'data-copy="admin"')
        self.assertContains(panel, 'data-copy="new-pw"')
        log = Operation.objects.filter(lab=self.lab).latest("pk")
        self.assertNotIn("new-pw", log.log)
        refused = self.client.post(url, {"username": "", "password": "x"}, **HTMX)
        self.assertEqual(refused.status_code, 422)
        self.client.post(url, {"username": "", "password": ""}, **HTMX)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.login_hint, "admin / default-pw")

    def test_a_viewer_cannot_change_the_login(self) -> None:
        url = reverse("labs:stack-login", args=[self.lab.pk, self.instance.pk])
        self.client.force_login(make_user("someone"))
        self.assertIn(self.client.post(url, {"username": "x"}).status_code, (403, 404))
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.login_username, "")
