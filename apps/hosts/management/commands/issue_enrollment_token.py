"""Issue an enrollment token for a host from the command line (development and lab host test runs).

    manage.py issue_enrollment_token <host name>

Prints only the token, so that a script can pass it to the daemon enrollment. The previous
token of the host is revoked, as with "Reinstall daemon" on the host page.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.hosts.models import Host
from apps.hosts.services import issue_enrollment_token


class Command(BaseCommand):
    """Print a new enrollment token for a registered host."""

    help = "Issue a new enrollment token for a host and print it (revokes the previous one)."

    def add_arguments(self, parser) -> None:
        """The host name."""
        parser.add_argument("host", help="Name of a registered host.")

    def handle(self, *args, **options) -> None:
        """Issue the token and write it alone on stdout."""
        try:
            host = Host.objects.get(name=options["host"])
        except Host.DoesNotExist as exc:
            raise CommandError(f"No host named {options['host']!r}.") from exc
        token, _ = issue_enrollment_token(host)
        self.stdout.write(token)
