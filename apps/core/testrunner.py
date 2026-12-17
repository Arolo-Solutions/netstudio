"""Test runner of the project: Django's, with the daemon and public API rate limits off.

The rate limits count calls per client address in the cache, and every test client calls
from 127.0.0.1: across the suite, the enrollment and 401 tests would hit the limits of the
next ones. The tests of the limits turn them back on with ``override_settings``.

The limits are also set to 0 in the environment: the workers of ``--parallel`` read the
settings again (spawned processes on macOS), and the attribute set here would not reach them.
"""

import os

from django.conf import settings
from django.test.runner import DiscoverRunner

#: Set by the runner: the settings then take the fast hasher (the workers of --parallel).
FAST_HASHER_ENV = "NETSTUDIO_TEST_FAST_HASHER"
FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

RATE_LIMITS = (
    "DAEMON_RATE_LIMIT_PER_HOST",
    "DAEMON_RATE_LIMIT_ENROLL",
    "DAEMON_RATE_LIMIT_AUTH_FAILURES",
    "API_RATE_LIMIT_PER_TOKEN",
    "API_RATE_LIMIT_PER_USER",
    "API_RATE_LIMIT_AUTH_FAILURES",
    "DAEMON_RATE_LIMIT_TERMINAL",
    "TERMINAL_RATE_LIMIT_PER_USER",
)


class TestRunner(DiscoverRunner):
    """``DiscoverRunner`` that sets the daemon API rate limits to 0 (off) for the run."""

    def setup_test_environment(self, **kwargs) -> None:
        """Turn the rate limits off and use a fast password hasher, then set up the test
        environment as Django does."""
        for name in RATE_LIMITS:
            os.environ[name] = "0"
            setattr(settings, name, 0)
        # The tests make many users with a password: PBKDF2 (over a million rounds) costs
        # about a third of a second each. MD5 is for the tests only (settings read the same
        # variable, for the workers of --parallel).
        os.environ[FAST_HASHER_ENV] = "1"
        settings.PASSWORD_HASHERS = FAST_HASHERS
        super().setup_test_environment(**kwargs)
