"""``config/settings.py`` refuses a bad environment at start-up."""

import os
import runpy
from unittest import mock

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from apps.core.testrunner import RATE_LIMITS

SETTINGS = str(settings.BASE_DIR / "config" / "settings.py")
DEV_KEY = "AiCkSu5PseZeo9mE48FxItSjwXRDPPs9OvF8tQSIKLk="


def load(**env: str) -> dict:
    """Run the settings module with ``env`` over the current environment; return its globals."""
    with mock.patch.dict(os.environ, env):
        return runpy.run_path(SETTINGS)


class SecretKeyTests(SimpleTestCase):
    """``SECRET_KEY``: required, never empty."""

    def test_empty_is_refused(self) -> None:
        """An empty or blank key stops the start with ImproperlyConfigured."""
        for value in ("", "   "):
            with (
                self.subTest(value=value),
                self.assertRaisesMessage(ImproperlyConfigured, "SECRET_KEY is empty"),
            ):
                load(SECRET_KEY=value)

    def test_set_key_is_kept(self) -> None:
        """A set key is used as is."""
        self.assertEqual(load(SECRET_KEY="k" * 50)["SECRET_KEY"], "k" * 50)


class TestRunnerTests(SimpleTestCase):
    """The rate limits are off in the test processes, ``--parallel`` workers included."""

    def test_limits_off_in_the_environment(self) -> None:
        """A worker that loads the settings again gets 0 for every limit."""
        for name in RATE_LIMITS:
            with self.subTest(name=name):
                self.assertEqual(os.environ[name], "0")
                self.assertEqual(load()[name], 0)


class FieldEncryptionKeyTests(SimpleTestCase):
    """``FIELD_ENCRYPTION_KEY``: required; the public dev key only with DEBUG on."""

    PROD = {
        "DEBUG": "false",
        "NETSTUDIO_PUBLIC_URL": "https://netstudio.example",
        "IMAGE_STORE": "/srv/images",
        "GIT_WORKDIR": "/srv/git",
    }

    def test_dev_key_refused_outside_debug(self) -> None:
        """The key of .env.example stops a start with DEBUG off."""
        with self.assertRaisesMessage(ImproperlyConfigured, "public dev key"):
            load(**self.PROD, FIELD_ENCRYPTION_KEY=DEV_KEY)

    def test_dev_key_kept_in_debug(self) -> None:
        """With DEBUG on, the dev key is used."""
        self.assertEqual(
            load(DEBUG="true", FIELD_ENCRYPTION_KEY=DEV_KEY)["FIELD_ENCRYPTION_KEY"], DEV_KEY
        )

    def test_missing_or_empty_refused(self) -> None:
        """No key, or an empty one, stops the start."""
        with self.assertRaisesMessage(ImproperlyConfigured, "FIELD_ENCRYPTION_KEY is empty"):
            load(**self.PROD, FIELD_ENCRYPTION_KEY="")
        with mock.patch.dict(os.environ, self.PROD), self.assertRaises(KeyError):
            os.environ.pop("FIELD_ENCRYPTION_KEY")
            runpy.run_path(SETTINGS)

    def test_own_key_outside_debug(self) -> None:
        """A generated key is accepted with DEBUG off."""
        key = Fernet.generate_key().decode()
        self.assertEqual(load(**self.PROD, FIELD_ENCRYPTION_KEY=key)["FIELD_ENCRYPTION_KEY"], key)


class PublicUrlHostTests(SimpleTestCase):
    """The host of ``NETSTUDIO_PUBLIC_URL`` is always allowed."""

    def test_public_host_added(self) -> None:
        """The host name joins ALLOWED_HOSTS and the origin CSRF_TRUSTED_ORIGINS, once."""
        values = load(
            DEBUG="true",
            ALLOWED_HOSTS="127.0.0.1,localhost",
            NETSTUDIO_PUBLIC_URL="http://100.75.16.107:8000",
        )
        self.assertEqual(values["ALLOWED_HOSTS"], ["127.0.0.1", "localhost", "100.75.16.107"])
        self.assertIn("http://100.75.16.107:8000", values["CSRF_TRUSTED_ORIGINS"])
        again = load(
            DEBUG="true",
            ALLOWED_HOSTS="netstudio.example",
            NETSTUDIO_PUBLIC_URL="https://netstudio.example/",
        )
        self.assertEqual(again["ALLOWED_HOSTS"], ["netstudio.example"])
        self.assertEqual(again["CSRF_TRUSTED_ORIGINS"].count("https://netstudio.example"), 1)

    def test_ipv6_host_in_brackets(self) -> None:
        """An IPv6 address is allowed in its bracketed form, as Django expects it."""
        values = load(DEBUG="true", ALLOWED_HOSTS="", NETSTUDIO_PUBLIC_URL="http://[fd00::5]:8001")
        self.assertEqual(values["ALLOWED_HOSTS"], ["[fd00::5]"])
