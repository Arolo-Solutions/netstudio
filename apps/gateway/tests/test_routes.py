"""Pure rules of the lab gateway: names, routes, the Caddy snippet."""

from django.test import SimpleTestCase

from apps.gateway.routes import (
    MAX_LABEL,
    SITE_SNIPPET,
    Route,
    build_route,
    gateway_host,
    gateway_label,
    render_caddy,
)


class GatewayLabelTests(SimpleTestCase):
    """``<node>-<lab id>``, a valid DNS label (cut, with a short hash, when too long)."""

    def test_node_and_lab_id_in_lower_case(self):
        """The node name in lower case, then the lab id."""
        self.assertEqual(gateway_label("atlantic-maestro", 9), "atlantic-maestro-9")
        self.assertEqual(gateway_label("Atlantic-Maestro", 9), "atlantic-maestro-9")

    def test_host_adds_the_domain(self):
        """The label under the gateway domain."""
        self.assertEqual(
            gateway_host("atlantic-maestro", 9, "netstudio.example.com"),
            "atlantic-maestro-9.netstudio.example.com",
        )

    def test_domain_is_lower_cased_and_trimmed(self):
        """Spaces, case and a final dot of the domain do not reach the name."""
        self.assertEqual(
            gateway_host("r1", 3, " NetStudio.Example.COM. "), "r1-3.netstudio.example.com"
        )

    def test_a_one_label_domain(self):
        """A VPN DNS zone ``lab``: ``<node>-<lab>.lab``."""
        self.assertEqual(gateway_host("Atlantic-Maestro", 9, "lab"), "atlantic-maestro-9.lab")

    def test_the_dns_limit_is_63(self):
        """RFC 1035."""
        self.assertEqual(MAX_LABEL, 63)
        self.assertEqual(len(gateway_label("a" * 80, 9)), 63)

    def test_a_cut_ending_on_a_dash_drops_it(self):
        """No double dash where the name is cut."""
        label = gateway_label("c" * 53 + "-" + "d" * 20, 8)
        self.assertNotIn("--", label)
        self.assertRegex(label, r"^c+-[0-9a-f]{6}-8$")

    def test_a_label_at_the_limit_is_kept_whole(self):
        """63 characters exactly: no cut."""
        node = "n" * (MAX_LABEL - 3)
        self.assertEqual(gateway_label(node, 12), f"{node}-12")

    def test_a_long_label_is_cut_with_a_hash_and_fits(self):
        """The start of the name, a 6-character hash, the lab id."""
        label = gateway_label("a" * 63, 1234)
        self.assertLessEqual(len(label), MAX_LABEL)
        self.assertRegex(label, r"^a+-[0-9a-f]{6}-1234$")

    def test_two_long_names_with_the_same_start_stay_apart(self):
        """The hash is of the whole name."""
        self.assertNotEqual(gateway_label("x" * 60 + "one", 5), gateway_label("x" * 60 + "two", 5))

    def test_a_second_web_port_of_the_node_carries_its_port(self):
        """``<node>-<port>-<lab>``."""
        self.assertEqual(gateway_label("atlantic-maestro", 9, port=8080), "atlantic-maestro-8080-9")
        self.assertEqual(
            gateway_host("Maestro", 9, "netstudio.example.com", port=8080),
            "maestro-8080-9.netstudio.example.com",
        )

    def test_a_long_label_with_a_port_still_fits(self):
        """The cut leaves room for the port and the lab id."""
        label = gateway_label("e" * 63, 9, port=65535)
        self.assertLessEqual(len(label), MAX_LABEL)
        self.assertTrue(label.endswith("-65535-9"))

    def test_dashes_at_the_ends_of_the_node_are_dropped(self):
        """A DNS label neither starts nor ends with a dash."""
        self.assertEqual(gateway_label("-edge-", 2), "edge-2")

    def test_a_node_made_of_dashes_still_gets_a_label(self):
        """``node`` stands in for an empty name."""
        self.assertEqual(gateway_label("---", 2), "node-2")


class BuildRouteTests(SimpleTestCase):
    """A route per web forward: target on the lab host, backend scheme from ``web``."""

    def _route(self, **overrides):
        """The route of lab 9's Maestro, with ``overrides``."""
        values = {
            "node_name": "atlantic-maestro",
            "lab_id": 9,
            "web": "https",
            "host_address": "lab-host-1.example.com",
            "host_port": 20019,
            "domain": "netstudio.example.com",
        }
        values.update(overrides)
        return build_route(**values)

    def test_https_backend(self):
        """An https app: its own certificate is not checked."""
        route = self._route()
        self.assertEqual(route.host, "atlantic-maestro-9.netstudio.example.com")
        self.assertEqual(route.target, "https://lab-host-1.example.com:20019")
        self.assertTrue(route.tls_skip_verify)

    def test_http_backend_has_no_tls_option(self):
        """An http app: plain HTTP to the forward."""
        route = self._route(web="http", host_port=20020)
        self.assertEqual(route.target, "http://lab-host-1.example.com:20020")
        self.assertFalse(route.tls_skip_verify)

    def test_an_ipv6_host_address_is_bracketed(self):
        """``https://[2001:db8::5]:20019``."""
        self.assertEqual(
            self._route(host_address="2001:db8::5").target, "https://[2001:db8::5]:20019"
        )

    def test_a_forward_that_is_not_web_has_no_route(self):
        """``web=none`` is refused."""
        with self.assertRaises(ValueError):
            self._route(web="none")


class RenderCaddyTests(SimpleTestCase):
    """The snippet Caddy imports: one site per route, nothing else."""

    MAESTRO = Route(
        host="atlantic-maestro-9.netstudio.example.com",
        target="https://lab-host-1.example.com:20019",
        tls_skip_verify=True,
    )
    VPN = Route(
        host="atlantic-vpn-9.netstudio.example.com",
        target="http://lab-host-1.example.com:20020",
        tls_skip_verify=False,
    )

    def test_a_site_per_route(self):
        """Name, the shared site snippet, the proxy with streaming and the TLS option."""
        text = render_caddy([self.MAESTRO])
        self.assertIn("atlantic-maestro-9.netstudio.example.com {\n", text)
        self.assertIn(f"\timport {SITE_SNIPPET}\n", text)
        self.assertIn("\treverse_proxy https://lab-host-1.example.com:20019 {\n", text)
        self.assertIn("\t\ttransport http {\n\t\t\ttls_insecure_skip_verify\n\t\t}\n", text)
        self.assertIn("\t\tflush_interval -1\n", text)

    def test_open_streams_outlive_a_reload(self):
        """A WebSocket of one lab is not cut when the routes of another change."""
        self.assertIn("\t\tstream_close_delay 5m\n", render_caddy([self.VPN]))

    def test_an_http_route_has_no_tls_option(self):
        """No transport block for plain HTTP."""
        text = render_caddy([self.VPN])
        self.assertNotIn("tls_insecure_skip_verify", text)
        self.assertIn("reverse_proxy http://lab-host-1.example.com:20020 {", text)

    def test_no_route_gives_a_file_with_no_site(self):
        """Only the header comment: Caddy imports an empty snippet."""
        text = render_caddy([])
        self.assertTrue(text.startswith("#"))
        self.assertNotIn("{", text)

    def test_routes_are_sorted_so_the_file_is_stable(self):
        """The same routes in another order give the same text, sites in name order."""
        text = render_caddy([self.VPN, self.MAESTRO])
        self.assertEqual(text, render_caddy([self.MAESTRO, self.VPN]))
        self.assertLess(text.index("atlantic-maestro-9"), text.index("atlantic-vpn-9"))

    def test_the_braces_balance(self):
        """Every block is closed: Caddy refuses an unbalanced snippet."""
        text = render_caddy([self.MAESTRO, self.VPN])
        self.assertEqual(text.count("{"), text.count("}"))

    def test_no_access_check(self):
        """No access check by design: no authentication directive in the snippet."""
        text = render_caddy([self.MAESTRO])
        for word in ("basic_auth", "forward_auth", "policy", "email"):
            self.assertNotIn(word, text)


class AddressSafetyTests(SimpleTestCase):
    """Only plain addresses and DNS names reach the Caddyfile."""

    def test_unsafe_host_addresses_are_refused(self):
        """A scope id, a brace, a newline, a space: ``ValueError``."""
        for address in ("fe80::1%eth0", "fe80::1%x} {\\nrespond hi", "a b", "x}", "host\\n"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                build_route(
                    node_name="n",
                    lab_id=1,
                    web="http",
                    host_address=address,
                    host_port=20000,
                    domain="netstudio.example.com",
                )

    def test_plain_addresses_pass(self):
        """IPv4, IPv6, a DNS name in any case."""
        for address, target in (
            ("10.0.0.5", "http://10.0.0.5:20000"),
            ("2001:db8::5", "http://[2001:db8::5]:20000"),
            ("Lab-Host.Example.COM", "http://lab-host.example.com:20000"),
        ):
            route = build_route(
                node_name="n",
                lab_id=1,
                web="http",
                host_address=address,
                host_port=20000,
                domain="netstudio.example.com",
            )
            self.assertEqual(route.target, target)

    def test_the_host_form_refuses_a_scope_id(self):
        """``is_host_address`` refuses ``fe80::1%eth0`` (local to one machine)."""
        from apps.hosts.forms.host import is_host_address

        self.assertFalse(is_host_address("fe80::1%eth0"))
        self.assertTrue(is_host_address("fe80::1"))
