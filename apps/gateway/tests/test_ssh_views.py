"""The SSH config of the labs in the page, REST and MCP."""

from django.urls import reverse

from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.gateway.services.ssh import lab_ssh_config, user_ssh_config
from apps.labs.tests.test_forwards import UDP, ForwardFixture


class SshConfigServiceTests(ForwardFixture):
    """Which forwards, which labs, which login."""

    def test_ssh_and_netconf_of_the_lab(self):
        """Node ports 22 and 830 in TCP; the host's public address; the template login."""
        self.rule(port=22, host_port=20001)
        self.rule(port=830, host_port=20002)
        self.rule(port=443, host_port=20003)
        self.rule(port=22, host_port=20004, protocol=UDP)
        text = lab_ssh_config(self.lab)
        lab = self.lab.pk
        self.assertIn(
            f"Host spine1-{lab}\n    HostName lab-host-1.example.com\n    Port 20001\n", text
        )
        self.assertIn(f"Host spine1-{lab}-netconf\n", text)
        self.assertNotIn("20003", text)
        self.assertNotIn("20004", text)

    def test_the_node_login_wins_over_the_template(self):
        """``User`` from the node, never a password."""
        self.spine.credentials_username = "clab"
        self.spine.credentials_password = "s3cret-pw"
        self.spine.save()
        self.rule(port=22, host_port=20001)
        text = lab_ssh_config(self.lab)
        self.assertIn("    User clab\n", text)
        self.assertNotIn("s3cret-pw", text)

    def test_every_lab_the_user_reads(self):
        """The owner sees both labs, stopped ones too; the reader only the shared lab."""
        self.rule(port=22, host_port=20001)
        from apps.labs.models import PortForward

        PortForward.objects.create(
            lab=self.other, node=self.other_node, node_port=22, protocol="tcp", host_port=20005
        )
        owner = user_ssh_config(self.owner)
        self.assertIn(f"Host spine1-{self.lab.pk}\n", owner)
        self.assertIn(f"Host fw1-{self.other.pk}\n", owner)
        reader = user_ssh_config(self.reader)
        self.assertIn(f"Host spine1-{self.lab.pk}\n", reader)
        self.assertNotIn("fw1-", reader)


class SshConfigPageTests(ForwardFixture):
    """The dialog of the Access tab and the download: read access."""

    def test_dialog_and_download(self):
        """The dialog shows the file and the Include line; ``?download=1`` is the file."""
        self.rule(port=22, host_port=20001)
        self.client.force_login(self.reader)
        url = reverse("labs:ssh-config", args=[self.lab.pk])
        dialog = self.client.get(url, headers={"HX-Request": "true"})
        self.assertEqual(dialog.status_code, 200)
        self.assertContains(dialog, "Include ~/.ssh/netstudio/*.conf")
        self.assertContains(dialog, f"Host spine1-{self.lab.pk}")
        self.assertContains(dialog, "mkdir -p ~/.ssh/netstudio")
        self.assertContains(dialog, f"cat &gt; ~/.ssh/netstudio/lab-{self.lab.pk}.conf")
        self.assertContains(dialog, f"ssh spine1-{self.lab.pk}</code>")
        file = self.client.get(url + "?download=1")
        self.assertEqual(file["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn(f'filename="lab-{self.lab.pk}.conf"', file["Content-Disposition"])

    def test_a_lab_without_ssh_forward_says_so(self):
        """No empty file: a sentence that says what to add."""
        self.client.force_login(self.reader)
        url = reverse("labs:ssh-config", args=[self.lab.pk])
        dialog = self.client.get(url, headers={"HX-Request": "true"})
        self.assertContains(dialog, "No SSH (port 22) or NETCONF (port 830) forward")

    def test_the_access_tab_has_the_button(self):
        """A reader sees the SSH config button."""
        self.client.force_login(self.reader)
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=access")
        self.assertContains(page, reverse("labs:ssh-config", args=[self.lab.pk]))

    def test_no_access_is_404(self):
        """A lab the user cannot read is not revealed."""
        self.client.force_login(self.reader)
        url = reverse("labs:ssh-config", args=[self.other.pk])
        self.assertEqual(self.client.get(url + "?download=1").status_code, 404)


class SshConfigApiTests(ForwardFixture):
    """REST (text) and MCP give the same file."""

    def test_rest_and_mcp(self):
        """Lab file, file of every lab, the tool with and without ``lab_id``."""
        self.rule(port=22, host_port=20001)
        api = ApiClient(make_token(self.reader))
        lab = api.get(f"labs/{self.lab.pk}/ssh-config")
        self.assertEqual(lab.status_code, 200, lab.content)
        self.assertIn(f"Host spine1-{self.lab.pk}", lab.content.decode())
        every = api.get("ssh-config")
        self.assertEqual(every.status_code, 200)
        tool = McpClient(make_token(self.reader, name="mcp")).tool(
            "get_ssh_config", lab_id=self.lab.pk
        )
        self.assertFalse(tool["isError"], tool)
        self.assertEqual(tool["structuredContent"]["file_name"], f"lab-{self.lab.pk}.conf")
        self.assertIn(f"Host spine1-{self.lab.pk}", tool["structuredContent"]["config"])
        self.assertEqual(api.get(f"labs/{self.other.pk}/ssh-config").status_code, 404)
