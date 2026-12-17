"""``manage.py seed_demo``: load the demo data into a dev database.

Hosts, registries, images, templates, labs, users and teams of ``apps.seed.data``; one user per role

signs in with ``ModelBackend`` and the demo password. Runs only with ``DEBUG``; running it again
changes nothing (``apps.seed.services.demo``). ``--large`` adds the volume of the performance
budget: 20 labs, 206 nodes. The number of hosts follows the edition (one in Core).
"""

from django.core.management.base import BaseCommand, CommandError

from apps.seed.data import DEMO_PASSWORD, USERS
from apps.seed.services.demo import SeedRefused, seed_demo


class Command(BaseCommand):
    """Load the demo data."""

    help = "Load the demo data (hosts, images, templates, labs, users). DEBUG only."

    def add_arguments(self, parser) -> None:
        """``--large``: add 13 generated labs, on one more host if the edition allows it."""
        parser.add_argument(
            "--large",
            action="store_true",
            help="Also load 13 generated labs (20 labs, 206 nodes), on a fifth host if allowed.",
        )

    def handle(self, *args, **options) -> None:
        """Seed, then print the row counts and the demo accounts."""
        try:
            result = seed_demo(large=options["large"])
        except SeedRefused as exc:
            raise CommandError(str(exc)) from exc
        for label, count in result.items():
            self.stdout.write(f"{label}: {count}")
        accounts = ", ".join(f"{username} ({role})" for username, *_r, role in USERS)
        self.stdout.write(f"Demo users: {accounts}; password: {DEMO_PASSWORD}")
        self.stdout.write(self.style.SUCCESS("Demo data loaded"))
