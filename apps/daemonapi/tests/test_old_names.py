"""The names before the rename of the agent to the daemon (2026-11-03), still accepted.

A host whose daemon is not upgraded yet keeps calling ``/agent/v1/`` with ``agent_version``
and reads ``agent_id`` and ``X-NetStudio-Min-Agent-Version``; an old ``agent.sh --upgrade``
command fetches ``/install/agent.sh``.
"""

import json
import os
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.daemonapi.tests.helpers import REPORT, bearer
from apps.daemonapi.views.base import MIN_DAEMON_HEADER, MIN_DAEMON_HEADER_OLD
from apps.hosts.models import Host
from apps.hosts.services import issue_enrollment_token
from apps.hosts.tests.helpers import enroll, make_host

OLD_REPORT = {
    "agent_version": "0.1.0",
    **{key: value for key, value in REPORT.items() if key != "daemon_version"},
}


def old_post(client, path: str, body: dict, host: Host | None = None):
    """POST ``body`` to the API under its old prefix ``/agent/v1/``."""
    return client.post(
        f"/agent/v1/{path}",
        data=json.dumps(body),
        content_type="application/json",
        headers=bearer(host) if host else {},
    )


@override_settings(DAEMON_MIN_VERSION="0.1.0")
class OldDaemonTests(TestCase):
    """A daemon not upgraded: old prefix, old keys, old header."""

    def test_enroll_under_the_old_prefix_with_the_old_key(self) -> None:
        """Enrollment works; the answer has both ids and both minimum-version headers."""
        host = make_host()
        token, _ = issue_enrollment_token(host)
        response = old_post(self.client, "enroll", {"token": token, **OLD_REPORT})
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["daemon_id"], host.pk)
        self.assertEqual(body["agent_id"], host.pk)
        self.assertEqual(response.headers[MIN_DAEMON_HEADER], "0.1.0")
        self.assertEqual(response.headers[MIN_DAEMON_HEADER_OLD], "0.1.0")
        host.refresh_from_db()
        self.assertEqual(host.daemon_version, "0.1.0")

    def test_heartbeat_under_the_old_prefix(self) -> None:
        """An enrolled host's heartbeat with ``agent_version`` stores its version."""
        host = make_host()
        enroll(host)
        response = old_post(
            self.client, "heartbeat", {**OLD_REPORT, "agent_version": "0.3.0"}, host
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(MIN_DAEMON_HEADER_OLD, response.headers)
        host.refresh_from_db()
        self.assertEqual(host.daemon_version, "0.3.0")

    def test_the_new_key_wins(self) -> None:
        """With both keys, ``daemon_version`` is read."""
        host = make_host()
        enroll(host)
        body = {**REPORT, "daemon_version": "0.4.0", "agent_version": "0.3.0"}
        self.client.post(
            "/daemon/v1/heartbeat",
            data=json.dumps(body),
            content_type="application/json",
            headers=bearer(host),
        )
        host.refresh_from_db()
        self.assertEqual(host.daemon_version, "0.4.0")

    def test_missing_version_names_the_new_key(self) -> None:
        """Without either key the error names ``daemon_version``."""
        host = make_host()
        enroll(host)
        response = old_post(self.client, "heartbeat", {"facts": {}}, host)
        self.assertEqual(response.status_code, 400)
        self.assertIn("daemon_version", response.json()["message"])

    def test_reverse_gives_the_new_prefix(self) -> None:
        """URLs built by the server use ``/daemon/v1/``."""
        self.assertEqual(reverse("daemonapi:heartbeat"), "/daemon/v1/heartbeat")
        self.assertEqual(reverse("agentapi:heartbeat"), "/agent/v1/heartbeat")


@override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.net")
class OldInstallScriptTests(TestCase):
    """``/install/agent.sh`` serves the daemon script."""

    def test_alias_serves_the_daemon_script(self) -> None:
        """Same script as ``/install/daemon.sh``."""
        self.assertEqual(reverse("install:script"), "/install/daemon.sh")
        new = self.client.get("/install/daemon.sh")
        old = self.client.get("/install/agent.sh")
        self.assertEqual(old.status_code, 200)
        self.assertEqual(old.content, new.content)
        self.assertIn(b"netstudio-daemon", old.content)


class OldSettingNamesTests(SimpleTestCase):
    """``config.settings.env_daemon``: ``DAEMON_X``, else ``AGENT_X``, else the default."""

    def test_order(self) -> None:
        """The new name wins, the old one is the fallback, empty counts as unset."""
        from config.settings import env_daemon

        with mock.patch.dict(os.environ, {"DAEMON_X_TEST": "1", "AGENT_X_TEST": "2"}):
            self.assertEqual(env_daemon("X_TEST", "3"), "1")
        with mock.patch.dict(os.environ, {"DAEMON_X_TEST": "", "AGENT_X_TEST": "2"}):
            self.assertEqual(env_daemon("X_TEST", "3"), "2")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DAEMON_X_TEST", None)
            os.environ.pop("AGENT_X_TEST", None)
            self.assertEqual(env_daemon("X_TEST", "3"), "3")
