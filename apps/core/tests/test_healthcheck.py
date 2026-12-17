"""``deploy/healthcheck.py``: the probe of the web container sends a Host that Django allows."""

import os
import runpy
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

PROBE = runpy.run_path(str(settings.BASE_DIR / "deploy" / "healthcheck.py"))
probe_host = PROBE["probe_host"]


def host(**env: str) -> str:
    """Return the Host header of the probe with only ``env`` set."""
    with mock.patch.dict(os.environ, env, clear=True):
        return probe_host()


class ProbeHostTests(SimpleTestCase):
    """The settings always allow the host of ``NETSTUDIO_PUBLIC_URL``: the probe uses it."""

    def test_public_url_with_empty_allowed_hosts(self) -> None:
        """ALLOWED_HOSTS may be empty: the host of the public URL is allowed anyway."""
        self.assertEqual(
            host(ALLOWED_HOSTS="", NETSTUDIO_PUBLIC_URL="https://192.168.10.5"), "192.168.10.5"
        )

    def test_public_url_first(self) -> None:
        """The public URL wins over the first allowed host; a port is dropped."""
        env = {"ALLOWED_HOSTS": "other.example.net", "NETSTUDIO_PUBLIC_URL": "https://ns.lab:8443/"}
        self.assertEqual(host(**env), "ns.lab")

    def test_ipv6_public_url(self) -> None:
        """An IPv6 host is sent in brackets, as the settings allow it."""
        self.assertEqual(host(NETSTUDIO_PUBLIC_URL="https://[2001:db8::5]/"), "[2001:db8::5]")

    def test_without_public_url(self) -> None:
        """Without a public URL: the first allowed host, else localhost."""
        self.assertEqual(host(ALLOWED_HOSTS=".example.net, b.example.net"), "example.net")
        self.assertEqual(host(ALLOWED_HOSTS="*"), "localhost")
        self.assertEqual(host(), "localhost")
