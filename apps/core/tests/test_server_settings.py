"""The settings shown to administrators: allow-list, secrets never shown (settings page)."""

import json
import os
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from apps.core.server_settings import GROUPS, MASK, SECRET, URL, mask_url, server_settings

SENTINEL = "s3cr3t-sentinel-value"


def _rows() -> dict:
    """The rows by name."""
    return {row["name"]: row for group in server_settings() for row in group["settings"]}


class MaskUrlTests(SimpleTestCase):
    """A URL keeps its user, host and path; its password becomes ``***``."""

    def test_password_is_masked(self):
        """``redis://:pw@redis:6379/0``."""
        self.assertEqual(mask_url("redis://:pw@redis:6379/0"), f"redis://:{MASK}@redis:6379/0")
        self.assertEqual(
            mask_url("redis://user:pw@cache.example:6380/1"),
            f"redis://user:{MASK}@cache.example:6380/1",
        )

    def test_ipv6_host_keeps_its_brackets(self):
        """``[::1]`` stays a valid host."""
        self.assertEqual(mask_url("redis://:pw@[::1]:6379"), f"redis://:{MASK}@[::1]:6379")

    def test_no_password_is_unchanged(self):
        """Nothing to mask."""
        for url in ("redis://redis:6379/0", "https://id.example/.well-known", ""):
            self.assertEqual(mask_url(url), url)

    def test_an_unreadable_url_is_masked_whole(self):
        """A port that is not a number: the whole value is hidden, not shown raw."""
        self.assertEqual(mask_url("redis://:pw@host:port"), MASK)


class ServerSettingsTests(SimpleTestCase):
    """The rows: value in force, origin, secrets as set or not set."""

    def test_every_attribute_exists(self):
        """A typo in the list would show an empty value forever."""
        for group in GROUPS:
            for item in group.items:
                if item.attr is not None and item.shown is None:
                    with self.subTest(item=item.name):
                        self.assertTrue(hasattr(settings, item.attr), item.attr)

    def test_names_are_unique(self):
        """One row per setting."""
        names = [item.name for group in GROUPS for item in group.items]
        self.assertEqual(len(names), len(set(names)))

    @override_settings(
        SECRET_KEY=SENTINEL,
        FIELD_ENCRYPTION_KEY=SENTINEL,
        FIELD_ENCRYPTION_OLD_KEYS=[SENTINEL],
        OIDC_RP_CLIENT_SECRET=SENTINEL,
        CELERY_BROKER_URL=f"redis://:{SENTINEL}@redis:6379/0",
        CACHE_URL=f"redis://user:{SENTINEL}@redis:6379/1",
        DATABASES={
            **settings.DATABASES,
            "default": {**settings.DATABASES["default"], "PASSWORD": SENTINEL},
        },
    )
    def test_no_secret_value_is_ever_shown(self):
        """Secrets are ``set`` booleans; URL passwords are masked."""
        env = {"OIDC_OP_DISCOVERY_ENDPOINT": f"https://u:{SENTINEL}@id.example/x"}
        with mock.patch.dict(os.environ, env):
            text = json.dumps(server_settings())
            rows = _rows()
        self.assertNotIn(SENTINEL, text)
        for name in (
            "SECRET_KEY",
            "FIELD_ENCRYPTION_KEY",
            "FIELD_ENCRYPTION_OLD_KEYS",
            "OIDC_RP_CLIENT_SECRET",
            "DB_PASSWORD",
        ):
            with self.subTest(name=name):
                self.assertEqual(rows[name]["kind"], SECRET)
                self.assertIs(rows[name]["set"], True)
                self.assertNotIn("value", rows[name])
        self.assertEqual(rows["CELERY_BROKER_URL"]["value"], f"redis://:{MASK}@redis:6379/0")
        self.assertEqual(rows["CELERY_BROKER_URL"]["kind"], URL)

    @override_settings(OIDC_RP_CLIENT_SECRET="", FIELD_ENCRYPTION_OLD_KEYS=[])
    def test_an_empty_secret_is_not_set(self):
        """``set`` false, still no value."""
        rows = _rows()
        self.assertIs(rows["OIDC_RP_CLIENT_SECRET"]["set"], False)
        self.assertIs(rows["FIELD_ENCRYPTION_OLD_KEYS"]["set"], False)

    @override_settings(GATEWAY_DOMAIN="lab", DEBUG=False)
    def test_value_in_force_and_origin(self):
        """The value Django uses; ``env`` when the environment sets it, else ``default``."""
        env = {"GATEWAY_DOMAIN": "LAB.", "GATEWAY_TLS": ""}
        with mock.patch.dict(os.environ, env):
            rows = _rows()
        self.assertEqual(rows["GATEWAY_DOMAIN"]["value"], "lab")
        self.assertEqual(rows["GATEWAY_DOMAIN"]["origin"], "env")
        self.assertEqual(rows["GATEWAY_TLS"]["value"], "internal")
        self.assertEqual(rows["GATEWAY_TLS"]["origin"], "default")
        self.assertEqual(rows["DEBUG"]["value"], "false")

    def test_an_old_daemon_name_counts_as_set(self):
        """``AGENT_MIN_VERSION`` still sets ``DAEMON_MIN_VERSION``."""
        env = {"AGENT_MIN_VERSION": "0.2.0", "DAEMON_MIN_VERSION": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(_rows()["DAEMON_MIN_VERSION"]["origin"], "env")

    @override_settings(DAEMON_RESULT_MAX_BYTES=50 * 1024 * 1024)
    def test_a_computed_value_is_shown_in_its_unit(self):
        """The result limit in MB, as set."""
        self.assertEqual(_rows()["DAEMON_RESULT_MAX_MB"]["value"], "50")

    def test_groups_keep_their_order(self):
        """Server first, the gateway among them."""
        titles = [group["title"] for group in server_settings()]
        self.assertEqual(titles[0], "Server")
        self.assertIn("Lab gateway", titles)
