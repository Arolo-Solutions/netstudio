"""Test data of the web terminals: a running lab with a router and an app."""

import base64

from django.test import TestCase

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.daemonapi.tests.helpers import get, post
from apps.hosts.tests.helpers import enroll
from apps.labs.models import Lab, Node
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.operations.models import Job

HTMX = {"HTTP_HX_REQUEST": "true"}


def b64(data: bytes) -> str:
    """Return ``data`` in base64, as the daemon sends it."""
    return base64.b64encode(data).decode()


class TerminalTestCase(TestCase):
    """alice owns the running lab ``dc`` on an online host: router ``r1`` (SR Linux, login from
    its template hint) and app ``app1`` (a shell in its container)."""

    def setUp(self) -> None:
        """Create the host, the lab, its nodes; sign alice in."""
        self.host = make_host()
        enroll(self.host)
        self.host.refresh_from_db()
        self.router = make_template(credentials_hint="admin / NokiaSrl1!")
        self.app = make_template(
            "Linux host",
            category=Template.Category.APP,
            kind=Template.Kind.LINUX,
            default_image="ghcr.io/srl-labs/network-multitool:latest",
            vendor="Generic",
            port_forwards=(),
        )
        self.user = make_user("alice")
        self.lab = make_lab(self.user, self.host, name="dc")
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.refresh_from_db()
        self.r1 = make_node(
            self.lab,
            self.router,
            "r1",
            mgmt_ipv4="172.20.20.3",
            container_id="c-r1",
            runtime_state=Node.RuntimeState.RUNNING,
        )
        self.app1 = make_node(
            self.lab,
            self.app,
            "app1",
            mgmt_ipv4="172.20.20.4",
            container_id="c-app1",
            runtime_state=Node.RuntimeState.RUNNING,
        )
        self.client.force_login(self.user)

    # Daemon side.

    def next_job(self) -> dict:
        """Return the next job of the host, as the daemon long-poll gives it."""
        response = get(self.client, "jobs/next?wait=0", self.host)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def claim(self, job_id: int) -> dict:
        """Claim ``job_id`` as the daemon."""
        response = post(self.client, f"jobs/{job_id}/claim", host=self.host)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def poll(self, *sessions: dict, wait: int = 0) -> dict:
        """Poll the terminal input as the daemon, listing ``sessions``."""
        response = post(
            self.client, "terminals/poll", {"wait": wait, "sessions": list(sessions)}, self.host
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def output(self, *sessions: dict) -> dict:
        """Post terminal output as the daemon."""
        response = post(self.client, "terminals/output", {"sessions": list(sessions)}, self.host)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def result(self, job_id: int, status: str = "succeeded", error: str = "", **result) -> None:
        """Post the result of the terminal job."""
        response = post(
            self.client,
            f"jobs/{job_id}/result",
            {"status": status, "result": result, "error": error},
            self.host,
        )
        self.assertEqual(response.status_code, 200, response.content)

    def terminal_job(self, session) -> Job:
        """Return the job of ``session``."""
        return session.operation.jobs.get()
