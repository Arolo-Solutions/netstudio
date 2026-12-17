"""Host services: tokens, lifecycle and the commands of the host page."""

from django.test import TestCase, override_settings

from apps.core.edition import Edition
from apps.core.errors import Conflict
from apps.hosts.models import EnrollmentToken, Host, HostCheck
from apps.hosts.services import (
    active_enrollment_token,
    can_add_host,
    create_host,
    delete_host,
    hash_secret,
    host_counts,
    install_command,
    issue_enrollment_token,
    loopback_server_host,
    revoke_daemon,
    server_endpoint,
    set_maintenance,
    update_command,
)
from apps.hosts.tests.helpers import enroll, make_host


class TokenTests(TestCase):
    """Enrollment tokens: hashed, one active per host."""

    def test_token_is_stored_as_a_hash(self) -> None:
        """Only the SHA-256 of the token is kept."""
        host = make_host()
        token, row = issue_enrollment_token(host)
        self.assertTrue(token.startswith("nse_"))
        self.assertEqual(row.token_hash, hash_secret(token))
        self.assertNotIn(token, str(EnrollmentToken.objects.values_list()))

    def test_new_token_revokes_the_previous_one(self) -> None:
        """Generating a token revokes the previous one."""
        host = make_host()
        _, first = issue_enrollment_token(host)
        _, second = issue_enrollment_token(host)
        first.refresh_from_db()
        self.assertIsNotNone(first.revoked_at)
        self.assertEqual(active_enrollment_token(host), second)


class LifecycleTests(TestCase):
    """Register, maintenance, revoke, delete."""

    def test_create_host_issues_a_token(self) -> None:
        """A new host is pending with one active token."""
        host = Host(
            name="h1",
            address="h1.example.net",
            port_range_start=20000,
            port_range_end=20999,
            mgmt_pool="172.21.0.0/16",
        )
        token = create_host(host)
        self.assertEqual(host.status, Host.Status.PENDING)
        self.assertEqual(active_enrollment_token(host).token_hash, hash_secret(token))

    def test_host_limit_of_the_edition(self) -> None:
        """One host over the limit is refused; with no limit, hosts are added freely."""
        make_host(name="h1")
        new = Host(
            name="h2",
            address="h2.example.net",
            port_range_start=20000,
            port_range_end=20999,
            mgmt_pool="172.21.0.0/16",
        )
        with override_settings(EDITION=Edition(name="Test", max_hosts=1)):
            self.assertFalse(can_add_host())
            with self.assertRaisesMessage(Conflict, "NetStudio Test manages 1 lab host at most."):
                create_host(new)
        self.assertEqual(Host.objects.count(), 1)
        with override_settings(EDITION=Edition(name="Test", max_hosts=None)):
            self.assertTrue(can_add_host())
            create_host(new)
        self.assertEqual(Host.objects.count(), 2)

    def test_maintenance_on_and_off(self) -> None:
        """The status follows the flag on an enrolled host."""
        host = make_host()
        enroll(host)
        set_maintenance(host, True)
        self.assertEqual(Host.objects.get().status, Host.Status.MAINTENANCE)
        set_maintenance(host, False)
        self.assertEqual(Host.objects.get().status, Host.Status.ONLINE)

    def test_revoke_daemon(self) -> None:
        """The credential and the unused token are revoked; the host goes offline."""
        host = make_host()
        credential = enroll(host)
        issue_enrollment_token(host)
        revoke_daemon(host)
        credential.refresh_from_db()
        self.assertIsNotNone(credential.revoked_at)
        self.assertIsNone(active_enrollment_token(host))
        self.assertEqual(Host.objects.get().status, Host.Status.OFFLINE)

    def test_revoke_a_pending_host(self) -> None:
        """Without credential, revoking only revokes the token; the host stays pending."""
        host = make_host()
        issue_enrollment_token(host)
        revoke_daemon(host)
        self.assertIsNone(active_enrollment_token(host))
        self.assertEqual(Host.objects.get().status, Host.Status.PENDING)

    def test_delete_host(self) -> None:
        """Deleting a host removes its tokens, credential and checks."""
        host = make_host()
        enroll(host)
        issue_enrollment_token(host)
        HostCheck.objects.create(host=host, ok=True)
        delete_host(host)
        self.assertFalse(Host.objects.exists())
        self.assertFalse(EnrollmentToken.objects.exists())
        self.assertFalse(HostCheck.objects.exists())

    def test_host_counts(self) -> None:
        """Counts per status for the KPIs."""
        make_host("p1")
        enroll(make_host("o1"))
        enroll(make_host("m1"))
        set_maintenance(Host.objects.get(name="m1"), True)
        counts = host_counts()
        self.assertEqual(counts, {"online": 1, "maintenance": 1, "pending": 1, "offline": 0})


class CommandTests(TestCase):
    """Install and update commands."""

    @override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.com/")
    def test_https(self) -> None:
        """HTTPS server: no insecure flag; port 443 in the prerequisites."""
        self.assertEqual(
            install_command("nse_abc"),
            "curl -fsSL https://netstudio.example.com/install/daemon.sh | sudo sh -s -- "
            "--token nse_abc",
        )
        self.assertEqual(server_endpoint(), "netstudio.example.com:443")

    def test_loopback_host(self) -> None:
        """Loopback addresses and localhost are named; any other host is not."""
        cases = {
            "http://127.0.0.1:8000": "127.0.0.1",
            "http://127.1.2.3": "127.1.2.3",
            "http://localhost:8001/": "localhost",
            "http://[::1]:8000": "::1",
            "http://100.75.16.107:8000": "",
            "https://netstudio.example.com": "",
        }
        for url, expected in cases.items():
            with self.subTest(url=url), override_settings(NETSTUDIO_PUBLIC_URL=url):
                self.assertEqual(loopback_server_host(), expected)

    @override_settings(NETSTUDIO_PUBLIC_URL="http://10.0.0.5:8002")
    def test_plain_http_needs_the_insecure_flag(self) -> None:
        """A dev server over HTTP: the install script needs --insecure-http."""
        self.assertTrue(install_command("nse_abc").endswith("--token nse_abc --insecure-http"))
        self.assertTrue(update_command().endswith("--upgrade --insecure-http"))
        self.assertEqual(server_endpoint(), "10.0.0.5:8002")

    @override_settings(
        NETSTUDIO_PUBLIC_URL="https://192.0.2.10/", DAEMON_CA_CERT="/root/netstudio-ca.crt"
    )
    def test_private_authority(self) -> None:
        """A CA certificate path: curl trusts it and the script gets --ca-cert."""
        self.assertEqual(
            install_command("nse_abc"),
            "curl -fsSL --cacert /root/netstudio-ca.crt https://192.0.2.10/install/daemon.sh"
            " | sudo sh -s -- --token nse_abc --ca-cert /root/netstudio-ca.crt",
        )
        self.assertEqual(
            update_command(),
            "curl -fsSL --cacert /root/netstudio-ca.crt https://192.0.2.10/install/daemon.sh"
            " | sudo sh -s -- --upgrade --ca-cert /root/netstudio-ca.crt",
        )

    @override_settings(NETSTUDIO_PUBLIC_URL="https://192.0.2.10", DAEMON_CA_CERT="/root/my ca.crt")
    def test_private_authority_path_is_quoted(self) -> None:
        """A path with a space is quoted as one shell word, in both places."""
        command = install_command("nse_abc")
        self.assertIn("curl -fsSL --cacert '/root/my ca.crt' https://", command)
        self.assertTrue(command.endswith("--ca-cert '/root/my ca.crt'"))

    @override_settings(NETSTUDIO_PUBLIC_URL="http://10.0.0.5:8002", DAEMON_CA_CERT="/root/ca.crt")
    def test_ca_cert_ignored_over_plain_http(self) -> None:
        """Over http:// the CA certificate has no use: the commands do not change."""
        self.assertEqual(
            install_command("nse_abc"),
            "curl -fsSL http://10.0.0.5:8002/install/daemon.sh | sudo sh -s -- "
            "--token nse_abc --insecure-http",
        )
        self.assertNotIn("ca", update_command().replace("curl", ""))
