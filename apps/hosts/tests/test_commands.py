"""``manage.py issue_enrollment_token``."""

from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from apps.hosts.services import active_enrollment_token, hash_secret, issue_enrollment_token
from apps.hosts.tests.helpers import make_host


class IssueEnrollmentTokenTests(TestCase):
    """The command prints a new token and revokes the previous one."""

    def test_issue(self) -> None:
        """Only the token is printed; it is the host's active token."""
        host = make_host()
        _, previous = issue_enrollment_token(host)
        out = StringIO()
        call_command("issue_enrollment_token", host.name, stdout=out)
        token = out.getvalue().strip()
        self.assertTrue(token.startswith("nse_"))
        self.assertEqual(active_enrollment_token(host).token_hash, hash_secret(token))
        previous.refresh_from_db()
        self.assertIsNotNone(previous.revoked_at)

    def test_unknown_host(self) -> None:
        """An unknown host name is an error."""
        with self.assertRaisesMessage(CommandError, "No host named 'nope'"):
            call_command("issue_enrollment_token", "nope", stdout=StringIO())
