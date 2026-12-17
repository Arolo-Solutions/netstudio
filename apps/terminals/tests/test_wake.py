"""The long-polls of the terminals wake on PostgreSQL NOTIFY, on real commits."""

import threading
import time

from django.contrib.auth.models import Group
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.tests.helpers import make_template
from apps.labs.models import Lab, Node
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.terminals.models import TerminalSession
from apps.terminals.services.relay import (
    OutputItem,
    PollItem,
    daemon_output,
    daemon_poll,
    read_output,
)
from apps.terminals.services.sessions import add_input


class WakeTests(TransactionTestCase):
    """A waiting poll answers as soon as the other side commits, not at its next second.

    The user has no role: a ``TransactionTestCase`` flushes the role groups of the data
    migration, and the relay does not look at roles.
    """

    @classmethod
    def tearDownClass(cls) -> None:
        """Put back the role groups the flush removed: the test cases that run next need them."""
        super().tearDownClass()
        for role in Role:
            Group.objects.get_or_create(name=role.value)

    def setUp(self) -> None:
        """A connecting session of one node."""
        host = make_host()
        lab = make_lab(make_user("alice", role=None), host, "dc", state=Lab.State.RUNNING)
        node = make_node(lab, make_template(), "r1", runtime_state=Node.RuntimeState.RUNNING)
        now = timezone.now()
        self.session = TerminalSession.objects.create(
            lab=lab,
            node=node,
            host=host,
            user=lab.owner,
            method="ssh",
            status=TerminalSession.Status.CONNECTING,
            daemon_seen_at=now,
            browser_seen_at=now,
            last_input_at=now,
        )

    def waiting(self, call) -> tuple[threading.Thread, dict]:
        """Run ``call`` in a thread with its own connection; return it and its result."""
        result: dict = {}

        def run() -> None:
            started = time.monotonic()
            try:
                result["answer"] = call()
            finally:
                result["seconds"] = time.monotonic() - started
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        return thread, result

    def test_input_wakes_the_daemon_poll(self) -> None:
        """Typed input reaches a waiting daemon poll at once."""
        item = PollItem(self.session.pk, 0, 80, 24)
        thread, result = self.waiting(lambda: daemon_poll(self.session.host, [item], 10))
        time.sleep(0.3)
        add_input(self.session, b"ls\r")
        thread.join(5)
        self.assertEqual(len(result["answer"]["sessions"][0]["input"]), 1)
        self.assertLess(result["seconds"], 0.9)

    def test_output_wakes_the_browser_read(self) -> None:
        """Output reaches a waiting browser read at once."""
        thread, result = self.waiting(lambda: read_output(self.session, 0, "connecting", 10))
        time.sleep(0.3)
        daemon_output(self.session.host, [OutputItem(self.session.pk, 1, b"hello")])
        thread.join(5)
        self.assertEqual(len(result["answer"]["chunks"]), 1)
        self.assertLess(result["seconds"], 0.9)
