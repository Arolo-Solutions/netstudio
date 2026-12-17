"""Host models: constraints, validation and the computed status."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.hosts.facts import HostFacts
from apps.hosts.models import EnrollmentToken, Host
from apps.hosts.tests.helpers import enroll, make_host
from apps.hosts.versions import (
    _read_served_version,
    build_differs,
    build_of,
    is_older,
    parse_version,
)


class HostConstraintTests(TestCase):
    """Database constraints and ``clean()`` of ``Host``."""

    def test_port_range_order_is_enforced_by_the_database(self) -> None:
        """``port_range_start < port_range_end`` holds even without ``clean()``."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_host(port_range_start=30000, port_range_end=20000)

    def test_port_range_bounds_are_enforced_by_the_database(self) -> None:
        """Ports below 1024 are refused."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_host(port_range_start=80, port_range_end=2000)

    def test_name_is_unique(self) -> None:
        """Two hosts cannot share a name."""
        make_host("h1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_host("h1")

    def test_clean_refuses_a_bad_pool(self) -> None:
        """The pool: private IPv4 network, without host bits, at least as wide as a lab."""
        cases = {"nonsense": "CIDR", "fd00::/64": "CIDR", "172.20.0.0": "CIDR"}
        cases["172.20.1.0/16"] = "172.20.1.0/16 has host bits set. Did you mean 172.20.0.0/16?"
        cases["172.20.0.0/25"] = "at least a /24"
        for pool in ("224.0.0.0/8", "8.8.0.0/16", "127.0.0.0/16", "169.254.0.0/16", "0.0.0.0/8"):
            cases[pool] = f"{pool} is not a private range"
        cases["172.0.0.0/8"] = "172.0.0.0/8 is not a private range"
        for pool, message in cases.items():
            with self.subTest(pool=pool):
                host = Host(name="h", address="a", port_range_start=20000, port_range_end=29999)
                host.mgmt_pool = pool
                with self.assertRaises(ValidationError) as caught:
                    host.clean()
                self.assertIn(message, str(caught.exception.message_dict["mgmt_pool"]))
        for pool in ("10.0.0.0/8", "172.16.0.0/12", "172.31.0.0/16", "192.168.10.0/24"):
            with self.subTest(pool=pool):
                Host(
                    name="h",
                    address="a",
                    port_range_start=20000,
                    port_range_end=29999,
                    mgmt_pool=pool,
                ).clean()

    def test_derived_values(self) -> None:
        """Port range text, shown address and number of lab subnets."""
        host = make_host(public_address="198.51.100.4")
        self.assertEqual(host.port_range, "20000-29999")
        self.assertEqual(host.shown_address, "198.51.100.4")
        self.assertEqual(host.mgmt_subnet_count, 256)


class EnrollmentTokenTests(TestCase):
    """One active token per host."""

    def test_only_one_active_token_per_host(self) -> None:
        """A second unused, unrevoked token for the same host is refused by the database."""
        host = make_host()
        expires = timezone.now() + timedelta(hours=24)
        EnrollmentToken.objects.create(host=host, token_hash="a" * 64, expires_at=expires)
        with self.assertRaises(IntegrityError), transaction.atomic():
            EnrollmentToken.objects.create(host=host, token_hash="b" * 64, expires_at=expires)
        EnrollmentToken.objects.create(
            host=host, token_hash="c" * 64, expires_at=expires, revoked_at=timezone.now()
        )

    def test_is_valid(self) -> None:
        """Used, revoked and expired tokens are not valid."""
        host = make_host()
        now = timezone.now()
        token = EnrollmentToken(host=host, expires_at=now + timedelta(hours=1))
        self.assertTrue(token.is_valid(now))
        self.assertFalse(token.is_valid(now + timedelta(hours=2)))
        token.used_at = now
        self.assertFalse(token.is_valid(now))


@override_settings(DAEMON_MIN_VERSION="0.4.0", DAEMON_LATEST_VERSION="0.4.2")
class HostStatusTests(TestCase):
    """``compute_status()`` and ``refresh_status()``."""

    def test_pending_until_a_credential_is_issued(self) -> None:
        """A host without credential is pending, even in maintenance."""
        host = make_host(maintenance=True)
        self.assertEqual(host.compute_status(), (Host.Status.PENDING, ""))

    def test_online(self) -> None:
        """A host seen recently with Docker working and a recent daemon is online."""
        host = make_host()
        enroll(host)
        self.assertEqual(host.status, Host.Status.ONLINE)

    def test_maintenance_wins_over_offline(self) -> None:
        """The maintenance flag shows even when the daemon is silent."""
        host = make_host()
        enroll(host, seen=timezone.now() - timedelta(hours=1))
        host.maintenance = True
        host.refresh_status()
        self.assertEqual(host.status, Host.Status.MAINTENANCE)

    def test_offline_after_a_minute(self) -> None:
        """No news for more than 60 s: offline."""
        host = make_host()
        enroll(host)
        later = host.last_seen_at + timedelta(seconds=61)
        self.assertTrue(host.refresh_status(now=later))
        self.assertEqual(host.status, Host.Status.OFFLINE)
        self.assertFalse(host.refresh_status(now=later), "no change the second time")

    def test_offline_when_revoked(self) -> None:
        """A revoked credential: offline."""
        host = make_host()
        credential = enroll(host)
        credential.revoked_at = timezone.now()
        credential.save()
        host.refresh_status()
        self.assertEqual(host.status, Host.Status.OFFLINE)

    def test_error_when_docker_is_broken(self) -> None:
        """Facts reporting a broken Docker: error with its message."""
        host = make_host()
        enroll(host, docker_ok=False, docker_error="Cannot connect to the Docker daemon")
        self.assertEqual(host.status, Host.Status.ERROR)
        self.assertEqual(host.error_message, "Cannot connect to the Docker daemon")

    def test_error_when_isolation_cannot_work(self) -> None:
        """The daemon start-up check finds lab isolation cannot work: error with its reason."""
        host = make_host()
        enroll(
            host,
            isolation_ok=False,
            isolation_error="lab isolation cannot be enforced: no DROP rule",
        )
        self.assertEqual(host.status, Host.Status.ERROR)
        self.assertEqual(
            host.error_message,
            "Lab isolation cannot be enforced: no DROP rule. Fix Docker on the host,"
            " then restart the daemon.",
        )
        self.assertFalse(host.host_facts.isolation_ok)

    def test_isolation_not_checked_yet_or_working(self) -> None:
        """No isolation fact (older daemon, not checked yet) or a working one: online."""
        for facts in ({}, {"isolation_ok": True}):
            host = make_host(name=f"h{len(facts)}")
            enroll(host, **facts)
            self.assertEqual(host.status, Host.Status.ONLINE, facts)

    def test_error_when_the_daemon_is_too_old(self) -> None:
        """A daemon below DAEMON_MIN_VERSION: error."""
        host = make_host()
        enroll(host, daemon_version="0.3.9")
        self.assertEqual(host.status, Host.Status.ERROR)
        self.assertIn("0.3.9", host.error_message)

    def test_update_available(self) -> None:
        """A daemon above the minimum but below the latest is online with an update."""
        host = make_host()
        enroll(host, daemon_version="0.4.1")
        self.assertEqual(host.status, Host.Status.ONLINE)
        self.assertTrue(host.daemon_update_available)


class VersionAndFactsTests(TestCase):
    """Version parsing and the typed facts."""

    def test_parse_version(self) -> None:
        """Dotted numbers, an optional ``v`` and a suffix; trailing zeros do not matter."""
        self.assertEqual(parse_version("v0.4.2-dev"), (0, 4, 2))
        self.assertEqual(parse_version("1.0.0"), parse_version("1"))
        self.assertIsNone(parse_version("dev"))
        self.assertTrue(is_older("0.4.9", "0.10.0"))
        self.assertFalse(is_older("0.4.2", "nonsense"))
        self.assertTrue(is_older("nonsense", "0.1.0"))

    def test_build_is_ignored_by_comparisons(self) -> None:
        """``0.1.0+3f2a9c1``: the build does not count against the minimum or the latest."""
        self.assertEqual(parse_version("0.1.0+3f2a9c1"), (0, 1))
        self.assertFalse(is_older("0.1.0+3f2a9c1", "0.1.0"))
        self.assertTrue(is_older("0.1.0+3f2a9c1", "0.1.1+aaaaaaa"))
        self.assertEqual(build_of("0.1.0+3f2a9c1"), "3f2a9c1")
        self.assertEqual(build_of("0.1.0"), "")

    def test_build_differs(self) -> None:
        """Compared with ``version.txt`` of ``DAEMON_DIST_DIR``; unknown on either side: no."""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as dist:
            with override_settings(DAEMON_DIST_DIR=Path(dist)):
                self.assertFalse(build_differs("0.1.0+aaa"), "no version.txt")
            Path(dist, "version.txt").write_text("0.1.0+bbb\n")
            _read_served_version.cache_clear()
            with override_settings(DAEMON_DIST_DIR=Path(dist)):
                self.assertTrue(build_differs("0.1.0+aaa"))
                self.assertTrue(build_differs("0.1.0"), "a daemon built before builds")
                self.assertFalse(build_differs("0.1.0+bbb"))
                self.assertFalse(build_differs(""), "no report")

    def test_facts(self) -> None:
        """Usage in GB and percent, the meter step, missing values."""
        facts = HostFacts.from_json(
            {"cpu_percent": 41, "memory_total_bytes": 128 * 1024**3, "memory_free_bytes": 0}
        )
        self.assertEqual((facts.cpu.used, facts.cpu.step), (41, 40))
        self.assertEqual((facts.memory.used, facts.memory.total), (128, 128))
        self.assertTrue(facts.memory.high)
        self.assertIsNone(facts.disk)
        self.assertFalse(facts.has_resources)
        self.assertIsNone(HostFacts.from_json(None).cpu)
        self.assertIsNone(HostFacts.from_json({"cpu_percent": "high"}).cpu)

    def test_virtualization_facts(self) -> None:
        """Container host and /dev/kvm from the facts; an older daemon's facts assume nothing."""
        lxc = HostFacts.from_json({"virtualization": "lxc", "user_namespace": True, "kvm": False})
        self.assertTrue(lxc.in_container)
        self.assertTrue(lxc.no_kvm)
        userns = HostFacts.from_json({"virtualization": "none", "user_namespace": True})
        self.assertTrue(userns.in_container)
        vm = HostFacts.from_json({"virtualization": "kvm", "user_namespace": False, "kvm": True})
        self.assertFalse(vm.in_container)
        self.assertFalse(vm.no_kvm)
        old = HostFacts.from_json({"cpu_count": 4, "kvm": "yes"})
        self.assertEqual((old.virtualization, old.user_namespace, old.kvm), ("", None, None))
        self.assertFalse(old.in_container)
        self.assertFalse(old.no_kvm)

    def test_inotify_facts(self) -> None:
        """Cisco XRd need 4000 inotify instances and watches each; unknown is not short."""
        default = HostFacts.from_json(
            {"inotify_max_user_instances": 128, "inotify_max_user_watches": 489593}
        )
        self.assertEqual((default.inotify_instances, default.inotify_watches), (128, 489593))
        self.assertTrue(default.inotify_short(1))
        self.assertFalse(default.inotify_short(0))
        raised = HostFacts.from_json(
            {"inotify_max_user_instances": 64000, "inotify_max_user_watches": 489593}
        )
        self.assertFalse(raised.inotify_short(4))
        self.assertTrue(raised.inotify_short(17))  # 68000 instances needed
        unknown = HostFacts.from_json({"inotify_max_user_instances": "many"})
        self.assertIsNone(unknown.inotify_instances)
        self.assertFalse(unknown.inotify_short(4))
