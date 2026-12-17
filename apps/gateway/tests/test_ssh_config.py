"""The SSH client file of the labs: names, collisions, safety."""

from django.test import SimpleTestCase

from apps.gateway.ssh_config import (
    INCLUDE_LINE,
    Forward,
    assign_aliases,
    host_name,
    render_ssh_config,
)


def fwd(node="atlantic-pe1", lab=9, port=22, host="lab-host-1.example.com", hp=20022, user=""):
    """A forward of lab 9 by default."""
    return Forward(node, lab, port, host, hp, user)


class AliasTests(SimpleTestCase):
    """``<node>-<lab>``, ``-netconf`` for 830, the port pattern on a collision."""

    def test_ssh_and_netconf(self):
        """Port 22 is the gateway label without domain; 830 adds ``-netconf``."""
        blocks = assign_aliases([fwd(port=830, hp=20830), fwd()])
        self.assertEqual([b.alias for b in blocks], ["atlantic-pe1-9", "atlantic-pe1-9-netconf"])

    def test_name_in_lower_case(self):
        """As the gateway names."""
        self.assertEqual(assign_aliases([fwd(node="Atlantic-PE1")])[0].alias, "atlantic-pe1-9")

    def test_a_collision_takes_the_port_pattern(self):
        """Nodes ``R1`` and ``r1``: the later one is ``r1-22-9``."""
        blocks = assign_aliases([fwd(node="R1"), fwd(node="r1", hp=20023)])
        self.assertEqual(sorted(b.alias for b in blocks), ["r1-22-9", "r1-9"])

    def test_a_name_still_taken_is_left_out(self):
        """Three nodes with the same lower-case name: the third gets no block, with a reason."""
        blocks = assign_aliases(
            [fwd(node="R1"), fwd(node="r1", hp=20023), fwd(node="r1-", hp=20024)]
        )
        left = [b for b in blocks if not b.alias]
        self.assertEqual(len(left), 1)
        self.assertIn("used by another node", left[0].reason)

    def test_two_labs_do_not_meet(self):
        """The lab id is in the name."""
        blocks = assign_aliases([fwd(), fwd(lab=10)])
        self.assertEqual([b.alias for b in blocks], ["atlantic-pe1-10", "atlantic-pe1-9"])

    def test_the_order_does_not_change_the_names(self):
        """The same forwards in another order give the same blocks."""
        a = [fwd(node="R1"), fwd(node="r1", hp=20023)]
        self.assertEqual(render_ssh_config(a, "h"), render_ssh_config(list(reversed(a)), "h"))


class SafetyTests(SimpleTestCase):
    """Nothing in the file can add an option."""

    def test_host_name(self):
        """A plain IP or DNS name, lower case; IPv6 without brackets."""
        self.assertEqual(host_name("Lab.Example.COM."), "lab.example.com")
        self.assertEqual(host_name("2001:db8::5"), "2001:db8::5")
        for bad in ("fe80::1%eth0", "a b", "host\nProxyCommand x", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                host_name(bad)

    def test_a_bad_host_address_is_left_out(self):
        """No block, a comment says why."""
        text = render_ssh_config([fwd(host="x\n    ProxyCommand evil")], "h")
        self.assertNotIn("ProxyCommand", text)
        self.assertIn("# Left out: atlantic-pe1 port 22 of lab 9", text)

    def test_a_bad_user_is_dropped(self):
        """A login with a space or a line break gets no ``User`` line."""
        for user in ("ad min", "admin\n    ProxyCommand evil", 'a"b'):
            with self.subTest(user=user):
                text = render_ssh_config([fwd(user=user)], "h")
                self.assertNotIn("User ", text)
                self.assertNotIn("ProxyCommand", text)

    def test_the_header_stays_a_comment(self):
        """A lab name with a line break does not end the comment."""
        text = render_ssh_config([], "lab x\nProxyCommand evil")
        self.assertTrue(all(line.startswith("#") for line in text.splitlines()))


class RenderTests(SimpleTestCase):
    """The file itself."""

    def test_a_block(self):
        """HostName, Port, User, then the host key options."""
        text = render_ssh_config([fwd(user="clab")], "NetStudio: lab 9")
        self.assertIn(
            "Host atlantic-pe1-9\n"
            "    HostName lab-host-1.example.com\n"
            "    Port 20022\n"
            "    User clab\n"
            "    StrictHostKeyChecking no\n"
            "    UserKnownHostsFile /dev/null\n"
            "    LogLevel ERROR\n",
            text,
        )

    def test_no_user_no_line(self):
        """ssh then uses the local user."""
        self.assertNotIn("User ", render_ssh_config([fwd()], "h"))

    def test_header_and_include_hint(self):
        """The header and the one-time Include line, as comments."""
        text = render_ssh_config([], "NetStudio: lab 9")
        self.assertTrue(text.startswith("# NetStudio: lab 9\n"))
        self.assertIn(f"# Once, at the top of ~/.ssh/config: {INCLUDE_LINE}\n", text)
        self.assertNotIn("Host ", text)


class ShellCommandTests(SimpleTestCase):
    """The commands the dialog gives to copy."""

    def test_install_is_a_quoted_here_document(self):
        """The shell expands nothing; the file comes back whole."""
        from apps.gateway.ssh_config import install_command

        text = render_ssh_config([fwd(user="clab")], "h $HOME `x`")
        command = install_command(text, "lab-9.conf")
        self.assertTrue(command.startswith("cat > ~/.ssh/netstudio/lab-9.conf <<'NETSTUDIO_EOF'\n"))
        self.assertTrue(command.endswith("\nNETSTUDIO_EOF"))
        self.assertIn(text, command)

    def test_netconf_command_asks_for_the_subsystem(self):
        """``-s netconf`` for port 830 only."""
        from apps.gateway.ssh_config import ssh_command

        self.assertEqual(ssh_command("r1-9", 22), "ssh r1-9")
        self.assertEqual(ssh_command("r1-9-netconf", 830), "ssh r1-9-netconf -s netconf")
