"""Rate limits of the daemon API."""

from unittest import mock

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from apps.daemonapi.services import ratelimit
from apps.daemonapi.tests.helpers import REPORT, post
from apps.hosts.services import issue_enrollment_token, revoke_daemon
from apps.hosts.tests.helpers import enroll, make_host

LIMITS = {
    "DAEMON_RATE_LIMIT_PER_HOST": 3,
    "DAEMON_RATE_LIMIT_ENROLL": 2,
    "DAEMON_RATE_LIMIT_AUTH_FAILURES": 2,
}


@override_settings(**LIMITS)
class DaemonRateLimitTests(TestCase):
    """429 with ``Retry-After`` once a client is over a limit."""

    def setUp(self) -> None:
        """An enrolled host; counters start empty; the clock stays in one window."""
        cache.clear()
        self.addCleanup(cache.clear)
        clock = mock.patch("apps.daemonapi.services.ratelimit.time")
        clock.start().time.return_value = 1_000_030.0
        self.addCleanup(clock.stop)
        self.host = make_host()
        enroll(self.host)

    def assert_limited(self, response) -> None:
        """Check the 429 answer the daemon retries with backoff."""
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "rate_limited")
        self.assertTrue(1 <= int(response["Retry-After"]) <= ratelimit.WINDOW)

    def test_per_host(self) -> None:
        """A daemon over its calls per minute gets 429; another host is not affected."""
        for _ in range(3):
            self.assertEqual(post(self.client, "heartbeat", REPORT, self.host).status_code, 200)
        with self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING"):
            self.assert_limited(post(self.client, "heartbeat", REPORT, self.host))
        other = make_host("lab-host-2")
        enroll(other)
        self.assertEqual(post(self.client, "heartbeat", REPORT, other).status_code, 200)

    def test_enroll(self) -> None:
        """Enrollment attempts are limited per address, valid token or not."""
        token, _ = issue_enrollment_token(make_host("new-host"))
        for _ in range(2):
            response = post(self.client, "enroll", {"token": "nse_wrong", **REPORT})
            self.assertEqual(response.status_code, 401)
        with self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING"):
            self.assert_limited(post(self.client, "enroll", {"token": token, **REPORT}))
        other = post(self.client, "enroll", {"token": token, **REPORT}, REMOTE_ADDR="10.0.0.9")
        self.assertEqual(other.status_code, 201)

    def refused(self, authorization: str, **kwargs):
        """POST a heartbeat with ``authorization`` and check the 401."""
        response = self.client.post(
            "/daemon/v1/heartbeat",
            b"{}",
            "application/json",
            headers={"Authorization": authorization},
            **kwargs,
        )
        self.assertEqual(response.status_code, 401)
        return response

    def test_auth_failures_without_host_id(self) -> None:
        """Calls that present no host id count per address; an enrolled daemon there still works."""
        with self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING") as logs:
            self.refused("x")
            self.refused("Bearer nohostid")
            response = self.client.post(
                "/daemon/v1/heartbeat", b"{}", "application/json", headers={"Authorization": "x"}
            )
            self.assert_limited(response)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("rate limit auth-failures reached by address:127.0.0.1", logs.output[0])
        self.assertEqual(post(self.client, "heartbeat", REPORT, self.host).status_code, 200)
        self.refused("x", REMOTE_ADDR="10.0.0.9")

    def test_revoked_host_cannot_block_another_behind_one_address(self) -> None:
        """Two hosts behind one NAT: the revoked one reaches 429, the other keeps working."""
        other = make_host("lab-host-2")
        enroll(other)
        revoke_daemon(self.host)
        with self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING") as logs:
            for _ in range(2):
                self.assertEqual(post(self.client, "heartbeat", REPORT, self.host).status_code, 401)
            self.assert_limited(post(self.client, "heartbeat", REPORT, self.host))
        self.assertIn(f"reached by address:127.0.0.1/host:{self.host.pk}", logs.output[0])
        # Up to the per-host limit (3 here): the refusals of the revoked host do not count.
        for _ in range(3):
            self.assertEqual(post(self.client, "heartbeat", REPORT, other).status_code, 200)

    def test_guessed_secrets_block_the_guesser_only(self) -> None:
        """Wrong secrets for one host id stop that id from that address, not elsewhere."""
        with self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING"):
            self.refused(f"Bearer {self.host.pk}.wrong")
            # Leading zeros name the same host for the credential check: same count.
            self.refused(f"Bearer 00{self.host.pk}.wrong")
            response = self.client.post(
                "/daemon/v1/heartbeat",
                b"{}",
                "application/json",
                headers={"Authorization": f"Bearer {self.host.pk}.wrong"},
            )
            self.assert_limited(response)
        # The same guess from another address is only refused.
        self.refused(f"Bearer {self.host.pk}.wrong", REMOTE_ADDR="10.0.0.9")

    def test_failures_of_others_never_block_a_valid_daemon(self) -> None:
        """Anyone can send bad credentials naming a host: its daemon keeps working, from its
        own address and even from the address of the guesser."""
        with self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING"):
            for _ in range(2):
                self.refused(f"Bearer {self.host.pk}.wrong", REMOTE_ADDR="10.0.0.66")
            response = self.client.post(
                "/daemon/v1/heartbeat",
                b"{}",
                "application/json",
                headers={"Authorization": f"Bearer {self.host.pk}.wrong"},
                REMOTE_ADDR="10.0.0.66",
            )
            self.assert_limited(response)
        self.assertEqual(post(self.client, "heartbeat", REPORT, self.host).status_code, 200)
        response = post(self.client, "heartbeat", REPORT, self.host, REMOTE_ADDR="10.0.0.66")
        self.assertEqual(response.status_code, 200)

    @override_settings(DAEMON_RATE_LIMIT_PER_HOST=0)
    def test_zero_is_off(self) -> None:
        """A limit of 0 never refuses."""
        for _ in range(10):
            self.assertEqual(post(self.client, "heartbeat", REPORT, self.host).status_code, 200)

    def test_cache_down_lets_calls_through(self) -> None:
        """A cache that fails never blocks the daemons."""
        with (
            mock.patch.object(ratelimit.cache, "add", side_effect=ConnectionError),
            mock.patch.object(ratelimit.cache, "get", side_effect=ConnectionError),
            self.assertLogs("apps.daemonapi.services.ratelimit", "WARNING"),
        ):
            for _ in range(5):
                response = post(self.client, "heartbeat", REPORT, self.host)
                self.assertEqual(response.status_code, 200)


class ClientAddressTests(SimpleTestCase):
    """The address the limits count."""

    def request(self, forwarded: str = ""):
        """Return a request from 172.18.0.5 (Caddy) with ``X-Forwarded-For``."""
        headers = {"X-Forwarded-For": forwarded} if forwarded else {}
        return RequestFactory().get("/", REMOTE_ADDR="172.18.0.5", headers=headers)

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_behind_caddy(self) -> None:
        """The last X-Forwarded-For entry (Caddy's) wins over the ones a client can forge."""
        address = ratelimit.client_address(self.request("6.6.6.6, 203.0.113.7"))
        self.assertEqual(address, "203.0.113.7")
        self.assertEqual(ratelimit.client_address(self.request()), "172.18.0.5")

    @override_settings(TRUST_X_FORWARDED_FOR=False)
    def test_direct(self) -> None:
        """Without a proxy (DEBUG), the header is ignored."""
        self.assertEqual(ratelimit.client_address(self.request("6.6.6.6")), "172.18.0.5")


class AuthFailureIdentTests(SimpleTestCase):
    """What the refused-call limit counts."""

    def ident(self, authorization: str) -> str:
        """Return the ident of a request from 172.18.0.5 with ``authorization``."""
        headers = {"Authorization": authorization} if authorization else {}
        request = RequestFactory().get("/", REMOTE_ADDR="172.18.0.5", headers=headers)
        return ratelimit.auth_failure_ident(request)

    @override_settings(TRUST_X_FORWARDED_FOR=False)
    def test_ident(self) -> None:
        """The client address with the presented host id when there is one."""
        self.assertEqual(self.ident("Bearer 42.secret"), "address:172.18.0.5/host:42")
        self.assertEqual(self.ident("bearer 0042.secret"), "address:172.18.0.5/host:42")
        for authorization in ("", "Bearer", "Bearer 42", "Bearer 42.", "Basic 42.x", "Bearer x.y"):
            self.assertEqual(self.ident(authorization), "address:172.18.0.5", authorization)
        # A non-ASCII digit is not a host id (int() would refuse it).
        self.assertEqual(self.ident("Bearer \u00b2.secret"), "address:172.18.0.5")
        # An id past a bigint, or past the 4300-digit limit of int(), is no host id.
        for daemon_id in ("9" * 5000, str(2**63), "0" * 30 + "1" * 20):
            self.assertEqual(self.ident(f"Bearer {daemon_id}.s"), "address:172.18.0.5")
        self.assertEqual(
            self.ident(f"Bearer {2**63 - 1}.s"), f"address:172.18.0.5/host:{2**63 - 1}"
        )
        self.assertEqual(self.ident(f"Bearer {'0' * 5000}7.s"), "address:172.18.0.5/host:7")
