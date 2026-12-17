"""Lab map: the Map tab, its side panels and the access strings of forwards."""

import json

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, Link, Node, NodeConfig, NodeVolume, PortForward
from apps.labs.services.forwards import access_command, rule_access
from apps.labs.services.topology import TopologyConflict, lab_payload, save_topology
from apps.labs.tests.helpers import (
    HTMX,
    make_app_template,
    make_host,
    make_lab,
    make_node,
    make_user,
)
from apps.labs.views.map import clicked_element
from apps.operations.models import Operation


class AccessCommandTests(SimpleTestCase):
    """Ready-to-copy access strings of a port forward."""

    def command(self, node_port: int, protocol: str = "tcp", hint: str = "admin / NokiaSrl1!"):
        """Return the access string of a rule on host port 20022 of ``lab-host-1``."""
        rule = PortForward(node_port=node_port, protocol=protocol, host_port=20022)
        return access_command(rule, "lab-host-1", hint)

    def test_commands_per_service(self) -> None:
        """SSH, NETCONF, HTTPS, HTTP and gNMI get a command, other ports the address."""
        cases = {
            22: "ssh admin@lab-host-1 -p 20022",
            830: "ssh admin@lab-host-1 -p 20022 -s netconf",
            443: "https://lab-host-1:20022",
            80: "http://lab-host-1:20022",
            57400: "gnmic -a lab-host-1:20022 -u admin -p NokiaSrl1! --skip-verify capabilities",
            179: "lab-host-1:20022",
        }
        for port, expected in cases.items():
            with self.subTest(port=port):
                self.assertEqual(self.command(port), expected)

    def test_service_wins_over_the_port(self) -> None:
        """The service of the template names the command: gNMI on 6030 (cEOS), NETCONF on
        2830; an unknown service falls back to the address."""
        rule = PortForward(node_port=6030, protocol="tcp", host_port=20022)
        self.assertEqual(
            access_command(rule, "lab-host-1", "", service="gnmi"),
            "gnmic -a lab-host-1:20022 --skip-verify capabilities",
        )
        rule.node_port = 2830
        self.assertEqual(
            access_command(rule, "lab-host-1", "", service="netconf"),
            "ssh lab-host-1 -p 20022 -s netconf",
        )
        self.assertEqual(
            access_command(rule, "lab-host-1", "", service="restconf"), "https://lab-host-1:20022"
        )
        self.assertEqual(access_command(rule, "lab-host-1", ""), "lab-host-1:20022")

    def test_login_from_hint(self) -> None:
        """The login comes from the credentials hint; without one the command names none."""
        self.assertEqual(self.command(22, hint="clab / clab@123"), "ssh clab@lab-host-1 -p 20022")
        self.assertEqual(self.command(22, hint=""), "ssh lab-host-1 -p 20022")
        self.assertEqual(self.command(830, hint=""), "ssh lab-host-1 -p 20022 -s netconf")
        self.assertEqual(
            self.command(57400, hint=""), "gnmic -a lab-host-1:20022 --skip-verify capabilities"
        )

    def test_template_without_credentials_has_no_login(self) -> None:
        """No ``admin@`` for any template without a hint, router or app."""
        for category in (
            Template.Category.APP,
            Template.Category.ROUTER,
            Template.Category.FIREWALL,
        ):
            with self.subTest(category=category):
                template = Template(category=category, credentials_hint="")
                rule = PortForward(node=Node(template=template), node_port=22, host_port=20022)
                self.assertEqual(rule_access(rule, "lab-host-1"), "ssh lab-host-1 -p 20022")
        for category in (Template.Category.APP, Template.Category.ROUTER):
            with self.subTest(category=category, hint="root / pw"):
                template = Template(category=category, credentials_hint="root / pw")
                rule = PortForward(node=Node(template=template), node_port=22, host_port=20022)
                self.assertEqual(rule_access(rule, "lab-host-1"), "ssh root@lab-host-1 -p 20022")

    def test_udp_is_the_address(self) -> None:
        """A UDP rule (SNMP) shows its address only."""
        self.assertEqual(self.command(161, protocol="udp"), "lab-host-1:20022")
        self.assertEqual(self.command(22, protocol="udp"), "lab-host-1:20022")


class ServiceAccessTests(TestCase):
    """The access string and the studio data follow the services of the template."""

    def test_rule_access_names_the_service_and_the_studio_gets_the_services(self) -> None:
        """A rule on 6030 of a cEOS template whose gNMI is 6030 gets ``gnmic``; the studio
        palette lists the services with their label, port and default."""
        from apps.labs.services.studio import template_data

        template = make_template(port_forwards=())
        template.services.create(service="gnmi", port=6030, default_on=False)
        template.services.create(service="ssh", port=22)
        lab = make_lab(make_user("ana"), make_host())
        node = make_node(lab, template)
        rule = PortForward(lab=lab, node=node, node_port=6030, protocol="tcp", host_port=20022)
        self.assertEqual(
            rule_access(rule, "lab-host-1"), "gnmic -a lab-host-1:20022 --skip-verify capabilities"
        )
        self.assertEqual(
            template_data(template, [])["services"],
            [
                {
                    "service": "ssh",
                    "label": "SSH",
                    "port": 22,
                    "protocol": "tcp",
                    "default_on": True,
                },
                {
                    "service": "gnmi",
                    "label": "gNMI",
                    "port": 6030,
                    "protocol": "tcp",
                    "default_on": False,
                },
            ],
        )


class ClickedElementTests(SimpleTestCase):
    """The element a panel is asked for, from the query string."""

    def parse(self, query: str):
        """Return ``clicked_element`` of ``query``."""
        from django.http import QueryDict

        return clicked_element(QueryDict(query))

    def test_explicit_ids(self) -> None:
        """``?device=`` and ``?link=`` name the element."""
        self.assertEqual(self.parse("device=node-4"), ("device", "node-4"))
        self.assertEqual(self.parse("link=link-9"), ("link", "link-9"))

    def test_netmap_event(self) -> None:
        """NetMap's ``htmx`` option sends the event and its JSON detail."""
        detail = json.dumps({"device": {"id": "node-4", "name": "spine1"}, "event": {}})
        self.assertEqual(self.parse(f"event=device:click&detail={detail}"), ("device", "node-4"))
        detail = json.dumps({"link": {"id": "mgmt-4"}})
        self.assertEqual(self.parse(f"event=link:click&detail={detail}"), ("link", "mgmt-4"))

    def test_bad_requests_are_404(self) -> None:
        """Anything else is not found."""
        from django.http import Http404

        for query in (
            "",
            "event=device:dblclick&detail={}",
            "event=device:click&detail=nope",
            "event=device:click&detail=[]",
            'event=device:click&detail={"device": {"id": 4}}',
            'event=link:click&detail={"device": {"id": "node-1"}}',
        ):
            with self.subTest(query=query), self.assertRaises(Http404):
                self.parse(query)


class MapTestCase(TestCase):
    """A lab with two routers, an app off the management network, forwards and configs."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The lab, its nodes and link, and users of every access."""
        cls.owner = make_user("alice")
        cls.reader = make_user("bob")
        cls.stranger = make_user("carol")
        cls.viewer = make_user("victor", Role.VIEWER)
        cls.host = make_host(public_address="lab-host-1.example.net")
        cls.lab = make_lab(cls.owner, cls.host, mgmt_subnet="172.20.3.0/24")
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        LabShare.objects.create(lab=cls.lab, user=cls.viewer, access=LabShare.Access.WRITE)
        router = make_template(credentials_hint="admin / NokiaSrl1!")
        app = make_app_template()
        cls.spine = make_node(
            cls.lab, router, "spine1", mgmt_ipv4="172.20.3.11", mgmt_mode="fixed", label="core"
        )
        cls.leaf = make_node(cls.lab, router, "leaf1", x=200)
        cls.app = make_node(cls.lab, app, "grafana", mgmt_on=False, y=200)
        cls.link = Link.objects.create(
            lab=cls.lab, a_node=cls.spine, a_interface="e1-1", b_node=cls.leaf, b_interface="e1-2"
        )
        PortForward.objects.create(
            lab=cls.lab, node=cls.spine, node_port=22, host_port=20022,
            status=PortForward.Status.DEPLOYED, description="SSH",
        )  # fmt: skip
        PortForward.objects.create(
            lab=cls.lab, node=cls.spine, node_port=830, host_port=20830, description="NETCONF"
        )
        PortForward.objects.create(
            lab=cls.lab, node=cls.spine, node_port=443, host_port=20443,
            status=PortForward.Status.PENDING_REMOVE,
        )  # fmt: skip
        for version in (1, 2):
            NodeConfig.objects.create(
                node=cls.spine, version=version, content="set /", sha256="0" * 64, origin="stop"
            )
        NodeVolume.objects.create(
            node=cls.app, name="data", path="/var/lib/grafana", size_bytes=2048
        )

    def setUp(self) -> None:
        """Sign in as the owner."""
        self.client.force_login(self.owner)

    def panel(self, lab: Lab | None = None, htmx: bool = True, **query):
        """GET the panel of ``query`` (``device=`` or ``link=`` or a NetMap event)."""
        url = reverse("labs:map-panel", args=[(lab or self.lab).pk])
        return self.client.get(url, query, **(HTMX if htmx else {}))


class MapTabTests(MapTestCase):
    """The Map tab is the default tab of the lab page."""

    def test_default_tab(self) -> None:
        """The lab page opens on the map, with the NetMap libraries and the map config."""
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["tab"], "map")
        self.assertContains(response, 'data-lab-map="map-config"')
        self.assertContains(response, "libs/netmap-7de6e9d.js")
        self.assertContains(response, "js/labmap.js")
        self.assertContains(response, "js/mapfit.js")  # fit with a zoom cap
        self.assertContains(response, "js/mapexport.js")  # SVG export as on screen
        self.assertContains(response, "data-map-reset")  # session layout
        self.assertContains(response, "data-map-save")  # saved for everyone
        self.assertContains(response, 'id="lab-state-badge"')
        config = response.context["map_config"]
        self.assertEqual(config["mapUrl"], reverse("labs:map", args=[self.lab.pk]))
        self.assertEqual(config["stateUrl"], reverse("labs:map-state", args=[self.lab.pk]))
        self.assertEqual(config["panelUrl"], reverse("labs:map-panel", args=[self.lab.pk]))
        self.assertEqual(config["key"], "draft.0.")
        # The rules of the node menu are the server's (map.json): none of them in the config.
        for key in ("canWrite", "restartStates", "restartUrl", "extractUrl", "hostName"):
            self.assertNotIn(key, config)
        # Export: an SVG image or a Draw.io diagram.
        self.assertContains(response, 'data-map-export="svg"')
        self.assertContains(response, 'data-map-export="drawio"')
        self.assertContains(response, "Draw.io diagram")
        self.assertContains(response, "Full screen")
        # Full screen: the lab name, its state and an exit button, shown by labs.css is-full.
        self.assertContains(response, "Exit full screen")
        self.assertContains(
            response, '<span id="map-full-state"><span class="badge--gray">Draft</span></span>'
        )
        self.assertNotContains(response, "hx-swap-oob", msg_prefix="no out-of-band in a page")
        self.assertContains(response, "Management network</button>", html=False)
        self.assertContains(response, "No live state while the lab is draft")

    def test_offline_host_config(self) -> None:
        """Host offline: the key of the map config has the state unknown, as map-state.json,
        and the legend says why there is no live state."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        Host.objects.filter(pk=self.lab.host_id).update(status=Host.Status.OFFLINE)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertEqual(response.context["map_config"]["key"], "unknown.0.")
        self.assertContains(response, "No live state while the host is offline")
        state = self.client.get(reverse("labs:map-state", args=[self.lab.pk])).json()
        self.assertEqual(state["lab"]["key"], "unknown.0.")

    def test_htmx_tab_fragment(self) -> None:
        """An HTMX tab click gets the map fragment only."""
        response = self.client.get(
            reverse("labs:detail", args=[self.lab.pk]),
            {"tab": "map"},
            **HTMX,
            HTTP_HX_TARGET="tab-content",
        )
        self.assertContains(response, 'id="map-side"')
        self.assertContains(response, 'id="map-config"')
        self.assertNotContains(response, "<html")

    def test_read_access_config(self) -> None:
        """A read-only user gets no node action in the menus of map.json and map-state.json."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.client.force_login(self.reader)
        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        state = self.client.get(reverse("labs:map-state", args=[self.lab.pk])).json()
        for devices in (data["devices"], state["devices"]):
            self.assertEqual({len(device["menu"]) for device in devices}, {0})

    def test_deployed_legend(self) -> None:
        """A deployed lab shows its state in the legend, with the dot of its status, and the
        legend item draws itself again on lab-state."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertContains(response, '<i class="dot-green"></i>Lab running')
        self.assertContains(response, 'hx-trigger="lab-state from:body"')


class MapLegendTests(MapTestCase):
    """``GET /labs/<id>/map/legend``: the lab state item of the legend."""

    def legend(self, htmx: bool = True):
        """GET the legend item of the lab."""
        url = reverse("labs:map-legend", args=[self.lab.pk])
        return self.client.get(url, **(HTMX if htmx else {}))

    def test_states(self) -> None:
        """Draft, running with a node not ready, degraded, host offline: dot and text."""
        response = self.legend()
        self.assertContains(
            response, '<i class="dot-gray"></i>No live state while the lab is draft'
        )
        self.assertNotContains(response, "<html")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.nodes.update(runtime_state="running", health="starting")
        self.assertContains(
            self.legend(), '<i class="dot-green"></i>Lab running, 0 / 3 nodes ready'
        )
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEGRADED)
        self.assertContains(self.legend(), '<i class="dot-amber"></i>Lab degraded')
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        self.assertContains(self.legend(), "No live state while the host is offline")

    def test_full_screen_state_follows(self) -> None:
        """The answer also draws the state badge of the full-screen map, out of band."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.assertContains(
            self.legend(),
            '<span id="map-full-state" hx-swap-oob="true"><span class="badge--green">Running'
            "</span></span>",
        )

    def test_full_page_redirects_to_the_map(self) -> None:
        """Opened directly, the URL goes to the Map tab; a stranger gets 404."""
        response = self.legend(htmx=False)
        self.assertRedirects(response, f"{reverse('labs:detail', args=[self.lab.pk])}?tab=map")
        self.client.force_login(self.stranger)
        self.assertEqual(self.legend().status_code, 404)


class MapMenuTests(MapTestCase):
    """The right-click menu of a node, sent by the server in map.json and map-state.json
    (was computed by labmap.js, tests/js/labmap-menu.test.mjs)."""

    def menu(self, name: str = "spine1", source: str = "labs:map") -> list[dict]:
        """Return the menu of node ``name`` in ``map.json`` (or ``map-state.json``)."""
        data = self.client.get(reverse(source, args=[self.lab.pk])).json()
        node = Node.objects.get(lab=self.lab, name=name)
        return next(d for d in data["devices"] if d["id"] == f"node-{node.pk}")["menu"]

    def actions(self, name: str = "spine1") -> list[tuple]:
        """Return ``(id, label, disabled, url)`` of each item, the same in both files."""
        menus = [self.menu(name, source) for source in ("labs:map", "labs:map-state")]
        self.assertEqual(menus[0], menus[1])
        return [(i["id"], i["label"], i["disabled"], i["url"]) for i in menus[0]]

    def run_lab(self, state: str = Lab.State.RUNNING) -> None:
        """Put the lab in ``state`` with its nodes running."""
        Lab.objects.filter(pk=self.lab.pk).update(state=state)
        self.lab.nodes.update(runtime_state="running")

    def test_host_offline_first(self) -> None:
        """Host offline: Stop, Restart and Extract name the host, disabled, even with an
        operation in progress."""
        self.run_lab()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        Operation.objects.create(
            kind=Operation.Kind.NODE_RESTART, lab=self.lab, host=self.host, options={"node": "x"}
        )
        blocked = f"Host {self.host.name} is offline"
        self.assertEqual(
            self.actions(),
            [
                ("stop", f"Stop ({blocked})", True, None),
                ("restart", f"Restart ({blocked})", True, None),
                ("extract", f"Extract configuration ({blocked})", True, None),
            ],
        )
        self.assertEqual(self.menu()[0]["title"], blocked)

    def test_running_lab(self) -> None:
        """A running node of a running lab: Stop, Restart and Extract open their dialog."""
        self.run_lab()
        node = f"?node={self.spine.pk}"
        self.assertEqual(
            self.actions(),
            [
                ("stop", "Stop…", False, reverse("labs:stop-node", args=[self.lab.pk]) + node),
                (
                    "restart",
                    "Restart…",
                    False,
                    reverse("labs:restart-node", args=[self.lab.pk]) + node,
                ),
                (
                    "extract",
                    "Extract configuration…",
                    False,
                    reverse("labs:configs-extract", args=[self.lab.pk]) + node,
                ),
            ],
        )

    def test_node_state(self) -> None:
        """A node stopped from NetStudio offers Start; one exited on its own, Restart only."""
        self.run_lab()
        Node.objects.filter(pk=self.spine.pk).update(runtime_state="exited", user_stopped=True)
        self.assertEqual([a[:2] for a in self.actions()][:1], [("start", "Start…")])
        Node.objects.filter(pk=self.spine.pk).update(user_stopped=False)
        self.assertEqual([a[0] for a in self.actions()], ["restart", "extract"])

    def test_lab_not_running_then_busy(self) -> None:
        """A stopped lab, then a degraded one with an operation in progress."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.assertEqual(
            [a[1] for a in self.actions()],
            [
                "Stop (the lab is not running)",
                "Restart (the lab is not running)",
                "Extract configuration (the lab is not running)",
            ],
        )
        self.run_lab(Lab.State.DEGRADED)
        Operation.objects.create(
            kind=Operation.Kind.NODE_RESTART, lab=self.lab, host=self.host, options={"node": "x"}
        )
        self.assertEqual(
            [a[1] for a in self.actions()][1:],
            [
                "Restart (an operation is in progress)",
                "Extract configuration (an operation is in progress)",
            ],
        )

    def test_automatic_run_leaves_stop_start_and_restart_open(self) -> None:
        """ "Enable management services" after a start: Stop, Start and Restart cancel it,
        Extract waits."""
        self.run_lab()
        Operation.objects.create(
            kind=Operation.Kind.SERVICES_ENABLE, lab=self.lab, host=self.host, status="running"
        )
        self.assertEqual(
            [a[1] for a in self.actions()],
            ["Stop…", "Restart…", "Extract configuration (an operation is in progress)"],
        )
        Node.objects.filter(name="spine1").update(
            runtime_state=Node.RuntimeState.EXITED, user_stopped=True
        )
        self.assertEqual(
            [a[1] for a in self.actions()],
            ["Start…", "Extract configuration (an operation is in progress)"],
        )

    def test_app_without_extraction_and_mgmt(self) -> None:
        """An app without extraction: no Extract; the management network device: no menu."""
        self.run_lab()
        self.assertEqual([a[0] for a in self.actions("grafana")], ["stop", "restart"])
        data = self.client.get(reverse("labs:map", args=[self.lab.pk]), {"mgmt": "1"}).json()
        mgmt = next(d for d in data["devices"] if d["id"] == "mgmt")
        self.assertNotIn("menu", mgmt)

    def test_empty_lab(self) -> None:
        """A lab without node says where nodes are added."""
        empty = make_lab(self.owner, self.host, name="empty")
        response = self.client.get(reverse("labs:detail", args=[empty.pk]))
        self.assertContains(response, "Nodes and links are added in the studio.")


class NodePanelTests(MapTestCase):
    """Click on a node: details, forwards with access strings, volumes, configs, actions."""

    def test_panel_draws_itself_again(self) -> None:
        """The panel asks for itself again on lab-state and lab-action, so its Stop, Start
        and Restart follow an operation that starts or ends."""
        url = reverse("labs:map-panel", args=[self.lab.pk])
        response = self.panel(device=f"node-{self.spine.pk}")
        self.assertContains(
            response,
            f'data-map-refresh hx-get="{url}?device=node-{self.spine.pk}" '
            'hx-trigger="lab-state from:body, lab-action from:body"',
        )

    def test_node_panel(self) -> None:
        """The panel of a router, through the NetMap event."""
        detail = json.dumps({"device": {"id": f"node-{self.spine.pk}"}})
        response = self.panel(event="device:click", detail=detail)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lab/partials/map_node.html")
        self.assertIn("HX-Request", response["Vary"])
        for text in (
            "spine1",
            "core",
            "ghcr.io/nokia/srlinux:25.7.1",
            "172.20.3.11",
            "fixed",
            "admin / NokiaSrl1!",
            "22/tcp",
            '<b>NETCONF</b> <span class="ns-muted ns-mono">830/tcp → :20830</span>',
            "<b>HTTPS</b>",  # no description: the usual service of 443/tcp names it
            "Works after a redeploy",
            'href="https://lab-host-1.example.net:20443"',
            "Pending removal",
            "2 versions",
            "Boots with v2 at next start",
            "Restart",
        ):
            with self.subTest(text=text):
                self.assertContains(response, text, html=False)
        # One block per forward: the command in view with its copy button, as on the Access
        # tab, and Open on a web one; none yet for a rule that works after a redeploy.
        self.assertContains(
            response, "<code>ssh admin@lab-host-1.example.net -p 20022</code>", html=False
        )
        self.assertContains(response, 'data-copy="ssh admin@lab-host-1.example.net -p 20022"')
        self.assertNotContains(response, "-p 20830 -s netconf")
        self.assertNotContains(response, "lab-side-info", msg_prefix="no command in a tooltip")
        self.assertContains(response, 'data-action="map-open-forward"', count=1)
        self.assertNotContains(response, "Extract configuration", msg_prefix="not greyed out")

    def test_app_panel(self) -> None:
        """An app off the management network: no forwards, its volumes, no extraction."""
        response = self.panel(device=f"node-{self.app.pk}")
        self.assertContains(response, "Not on the management network")
        self.assertContains(response, "None.")
        self.assertContains(response, "put grafana on the management network first")
        self.assertContains(response, "/var/lib/grafana")
        self.assertContains(response, "2.0\xa0KB on lab-host-1")
        self.assertNotContains(response, "Saved configurations")
        self.assertNotContains(response, "Extract configuration")

    def test_router_without_config(self) -> None:
        """A router never extracted shows no version."""
        response = self.panel(device=f"node-{self.leaf.pk}")
        self.assertContains(response, "None yet.")
        self.assertContains(response, "Allocated at start")

    def test_actions_need_write_access(self) -> None:
        """Read-only users and viewers (role wins over a write share) get no actions."""
        for user in (self.reader, self.viewer):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.panel(device=f"node-{self.spine.pk}")
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "lab-actions")

    def test_restart_while_the_lab_runs(self) -> None:
        """Restart opens the restart dialog with the node chosen, only while the lab runs."""
        restart = reverse("labs:restart-node", args=[self.lab.pk])
        response = self.panel(device=f"node-{self.spine.pk}")
        self.assertNotContains(response, 'data-action="map-restart"')
        self.assertContains(response, "Only a running or degraded lab restarts a node")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        response = self.panel(device=f"node-{self.spine.pk}")
        self.assertContains(response, f'hx-get="{restart}?node={self.spine.pk}"')
        # The actions come right under the access, before the forwards, in view at 900 px.
        html = response.content.decode()
        self.assertLess(html.index('data-action="map-restart"'), html.index("Port forwards"))
        dialog = self.client.get(restart, {"node": self.spine.pk}, **HTMX)
        self.assertContains(dialog, f'<option value="{self.spine.pk}" selected>spine1', html=False)

    def test_automatic_run_leaves_the_node_actions(self) -> None:
        """ "Enable management services" after a start: the panel offers Stop and Restart of a
        running node, Start of a node stopped from NetStudio; each cancels the run."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.ONLINE)
        Node.objects.filter(pk=self.spine.pk).update(runtime_state=Node.RuntimeState.RUNNING)
        Node.objects.filter(pk=self.leaf.pk).update(
            runtime_state=Node.RuntimeState.EXITED, user_stopped=True
        )
        Operation.objects.create(
            kind=Operation.Kind.SERVICES_ENABLE, lab=self.lab, host=self.host, status="running"
        )
        response = self.panel(device=f"node-{self.spine.pk}")
        self.assertContains(response, 'data-action="map-stop"')
        self.assertContains(response, 'data-action="map-restart"')
        response = self.panel(device=f"node-{self.leaf.pk}")
        self.assertContains(response, 'data-action="map-start"')

    def test_host_offline(self) -> None:
        """Host offline: the node state is unknown and Restart says why up front."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        Node.objects.filter(pk=self.spine.pk).update(runtime_state=Node.RuntimeState.RUNNING)
        Node.objects.filter(pk=self.leaf.pk).update(runtime_state=Node.RuntimeState.EXITED)
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        response = self.panel(device=f"node-{self.spine.pk}")
        self.assertContains(response, 'title="Host lab-host-1 is offline">Unknown</span>')
        self.assertNotContains(response, "badge--green")
        self.assertNotContains(response, 'data-action="map-restart"')
        self.assertNotContains(response, 'data-action="map-extract"')
        # The state badge and Restart (no Extract button when it cannot run).
        self.assertContains(response, 'title="Host lab-host-1 is offline"', count=2)
        restart = reverse("labs:restart-node", args=[self.lab.pk])
        dialog = self.client.get(restart, {"node": self.spine.pk}, **HTMX)
        self.assertContains(dialog, 'id="restart-blocker"')
        self.assertContains(dialog, '<button class="btn btn-primary" type="submit" disabled>')
        self.assertNotContains(dialog, "(exited)")

    def test_node_of_another_lab(self) -> None:
        """A node of another lab is not found."""
        other = make_lab(self.owner, self.host, name="other")
        node = make_node(other, self.spine.template, "spine9")
        self.assertEqual(self.panel(device=f"node-{node.pk}").status_code, 404)
        self.assertEqual(self.panel(device="node-x").status_code, 404)
        self.assertEqual(self.panel(device="spine1").status_code, 404)


class LinkAndMgmtPanelTests(MapTestCase):
    """Click on a link, the management network or a management link."""

    def test_link_panel(self) -> None:
        """The two ends and their interfaces."""
        detail = json.dumps({"link": {"id": f"link-{self.link.pk}"}})
        response = self.panel(event="link:click", detail=detail)
        self.assertTemplateUsed(response, "lab/partials/map_link.html")
        self.assertContains(response, "spine1 ↔ leaf1")
        self.assertContains(response, "e1-1")
        self.assertContains(response, "e1-2")

    def test_mgmt_panel(self) -> None:
        """Subnet, gateway, outbound access, nodes on it and off it."""
        response = self.panel(device="mgmt")
        self.assertTemplateUsed(response, "lab/partials/map_mgmt.html")
        self.assertContains(response, "172.20.3.0/24")
        self.assertContains(response, "172.20.3.1")
        self.assertContains(response, "Nodes on it · 2")
        self.assertContains(response, "Not on it")
        self.assertContains(response, "grafana")
        self.assertContains(response, f"/labs/{self.lab.pk}/?tab=settings")

    def test_mgmt_link_panel(self) -> None:
        """A management link: the node and its address."""
        response = self.panel(link=f"mgmt-{self.spine.pk}")
        self.assertTemplateUsed(response, "lab/partials/map_mgmt_link.html")
        self.assertContains(response, "spine1 ↔ mgmt")
        self.assertContains(response, "172.20.3.11")
        # An app off the network has no management link.
        self.assertEqual(self.panel(link=f"mgmt-{self.app.pk}").status_code, 404)
        self.assertEqual(self.panel(link="mgmt-x").status_code, 404)
        self.assertEqual(self.panel(link="link-0").status_code, 404)


class PanelAccessTests(MapTestCase):
    """Access rules of the panel URL."""

    def test_full_page_redirects_to_the_map(self) -> None:
        """Opened directly, the panel URL goes to the Map tab."""
        response = self.panel(htmx=False, device=f"node-{self.spine.pk}")
        self.assertRedirects(response, f"/labs/{self.lab.pk}/?tab=map")

    def test_no_access_is_404(self) -> None:
        """A user without access gets 404, an anonymous one the login page (HX-Redirect)."""
        self.client.force_login(self.stranger)
        self.assertEqual(self.panel(device="mgmt").status_code, 404)
        self.client.logout()
        self.assertIn("login", self.panel(device="mgmt")["HX-Redirect"])
        self.assertEqual(self.panel(htmx=False, device="mgmt").status_code, 302)

    def test_bad_query_is_404(self) -> None:
        """No element in the query: 404."""
        self.assertEqual(self.panel().status_code, 404)


class MapStateTests(MapTestCase):
    """``map-state.json`` carries what the page redraws in place."""

    def test_state_has_key_and_tooltips(self) -> None:
        """The key of what the page shows of the lab and the hover rows of each device (the
        badge is drawn by the page head, live.html, not by the map)."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEGRADED)
        response = self.client.get(reverse("labs:map-state", args=[self.lab.pk]))
        data = response.json()
        self.assertEqual(data["lab"]["key"], "degraded.0.")
        self.assertNotIn("badge", data["lab"])
        spine = next(d for d in data["devices"] if d["id"] == f"node-{self.spine.pk}")
        rows = {row["key"]: row["value"] for row in spine["tooltip"]["rows"]}
        self.assertEqual(rows["Management IP"], "172.20.3.11")
        self.assertEqual(rows["State"], "unknown")

    def test_busy_while_an_operation_runs(self) -> None:
        """An operation in progress: ``busy`` and the fast poll, so the map disables Restart."""
        url = reverse("labs:map-state", args=[self.lab.pk])
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        data = self.client.get(url).json()
        self.assertEqual((data["lab"]["busy"], data["lab"]["poll_seconds"]), (False, 15))
        Operation.objects.create(
            kind=Operation.Kind.NODE_RESTART, lab=self.lab, host=self.host, options={"node": "x"}
        )
        data = self.client.get(url).json()
        self.assertEqual((data["lab"]["busy"], data["lab"]["poll_seconds"]), (True, 2))
        self.assertEqual(data["lab"]["key"], "running.1.")

    def test_offline_host_has_no_live_state(self) -> None:
        """A running lab on an offline host: lab and nodes unknown on the map."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.nodes.update(runtime_state="running")
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        data = self.client.get(reverse("labs:map-state", args=[self.lab.pk])).json()
        self.assertEqual(
            (data["lab"]["state"], data["lab"]["status"], data["lab"]["live"]),
            ("unknown", "unknown", False),
        )
        self.assertEqual({d["status"] for d in data["devices"]}, {"unknown"})

    def test_map_devices_carry_their_menu(self) -> None:
        """``map.json`` gives each node the menu of its actions (``MapMenuTests``)."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        extract = {d["name"]: any(i["id"] == "extract" for i in d["menu"]) for d in data["devices"]}
        self.assertEqual(extract, {"spine1": True, "leaf1": True, "grafana": False})


class MapLayoutTests(MapTestCase):
    """``POST /labs/<id>/map/layout``: the map layout saved for everyone."""

    def post(self, body: object):
        """Post ``body`` as JSON to the layout URL of the lab."""
        return self.client.post(
            reverse("labs:map-layout", args=[self.lab.pk]),
            data=json.dumps(body),
            content_type="application/json",
        )

    def test_saves_positions_and_moves_the_topology_version(self) -> None:
        """Only x and y move; the management device is ignored. The topology version moves, so
        that a studio opened before gets a conflict instead of writing old positions back."""
        self.client.force_login(self.owner)
        version = self.lab.topology_version
        response = self.post(
            {
                "positions": {
                    f"node-{self.spine.pk}": {"x": 12.34, "y": -5},
                    "mgmt": {"x": 1, "y": 1},
                }
            }
        )
        self.assertEqual(response.json(), {"saved": 1})
        self.spine.refresh_from_db()
        self.assertEqual((self.spine.x, self.spine.y), (12.3, -5.0))
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.topology_version, version + 1)
        stale = lab_payload(self.lab)
        stale["expected_version"] = version
        with self.assertRaises(TopologyConflict):
            save_topology(self.lab, stale, self.owner, version)
        data = self.client.get(reverse("labs:map", args=[self.lab.pk])).json()
        spine = next(d for d in data["devices"] if d["id"] == f"node-{self.spine.pk}")
        self.assertEqual(spine["position"], {"x": 12.3, "y": -5.0})

    def test_refusals(self) -> None:
        """A node of another lab, a bad number, no body: 400 and nothing written."""
        self.client.force_login(self.owner)
        other = make_lab(self.owner, self.host, name="other")
        stranger_node = make_node(other, self.spine.template, "r9")
        for body in (
            {"positions": {f"node-{stranger_node.pk}": {"x": 1, "y": 1}}},
            {"positions": {f"node-{self.spine.pk}": {"x": "nan", "y": 1}}},
            {"positions": {f"node-{self.spine.pk}": {"x": 1e12, "y": 1}}},
            {"positions": {f"node-{self.leaf.pk}": {"x": 5, "y": 5}, "node-x": {"x": 1}}},
            {"positions": {}},
            ["not", "a", "dict"],
        ):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status_code, 400)
        self.leaf.refresh_from_db()
        self.assertEqual(self.leaf.x, 200)

    def test_write_access_only(self) -> None:
        """A read share gets 403 and no Save button; a stranger gets 404."""
        self.client.force_login(self.reader)
        self.assertEqual(self.post({"positions": {}}).status_code, 403)
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertNotContains(page, "data-map-save")
        self.client.force_login(self.stranger)
        self.assertEqual(self.post({"positions": {}}).status_code, 404)
