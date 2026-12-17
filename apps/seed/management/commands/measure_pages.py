"""``manage.py measure_pages``: server time of the list and map pages.

Each page is requested in process with the Django test client, signed in as an administrator
(who sees every lab), so the time is the server time only: middleware, views, queries and
templates, no network and no browser. Every URL is asked once to warm up, then ``--runs``
times; its median must stay under ``--budget`` milliseconds, or the command fails.

The host page is measured on every host, the lab pages (Map tab, Activity tab, ``map.json``,
``map-state.json``) on every lab; the report gives the worst host or lab of each. Run it after
``seed_demo --large`` (which also seeds an operation history for the Activity pages).
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import User
from apps.seed.services.measure import PageError, measure_pages


class Command(BaseCommand):
    """Measure the server time of the list and map pages."""

    help = "Measure the server time of the list and map pages (run after seed_demo --large)."

    def add_arguments(self, parser) -> None:
        """``--runs``, ``--budget`` and ``--user``."""
        parser.add_argument("--runs", type=int, default=5, help="Timed requests per URL.")
        parser.add_argument(
            "--budget", type=float, default=300.0, help="Budget of the median, in ms."
        )
        parser.add_argument(
            "--user", default="alice", help="Administrator to sign in as (seed_demo user)."
        )

    def handle(self, *args, **options) -> None:
        """Measure, print one line per page and fail when a median is over the budget."""
        user = User.objects.filter(username=options["user"], is_active=True).first()
        if user is None:
            raise CommandError(f"No active user {options['user']!r}: run seed_demo first.")
        if options["runs"] < 1:
            raise CommandError("--runs must be at least 1.")
        try:
            results = measure_pages(user, runs=options["runs"])
        except PageError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"{'page':<16} {'urls':>4} {'median ms':>9} {'max ms':>8} {'queries':>7}  worst url"
        )
        over = []
        for result in results:
            self.stdout.write(
                f"{result.page:<16} {result.urls:>4} {result.median_ms:>9.1f} "
                f"{result.max_ms:>8.1f} {result.queries:>7}  {result.worst_url}"
            )
            if result.median_ms > options["budget"]:
                over.append(result.page)
        if over:
            raise CommandError(f"Over the {options['budget']:.0f} ms budget: {', '.join(over)}")
        self.stdout.write(self.style.SUCCESS(f"All pages under {options['budget']:.0f} ms"))
