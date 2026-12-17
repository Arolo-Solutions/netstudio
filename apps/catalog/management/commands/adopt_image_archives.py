"""``manage.py adopt_image_archives``: add to the library the archives of the store that no image
names, after the database was recreated with the image volume kept (``services.adopt``).

Run by ``deploy/entrypoint.sh`` at each start of the web container, after the migrations.
"""

from django.core.management.base import BaseCommand

from apps.catalog.images.services.adopt import adopt_archives


class Command(BaseCommand):
    """Adopt the orphan archives of the image store."""

    help = "Add to the library the archives of the image store that no image names."

    def handle(self, *args, **options) -> None:
        """Adopt, then print one line per image and the counts."""
        report = adopt_archives()
        for reference in report.adopted:
            self.stdout.write(f"adopted {reference}")
        self.stdout.write(f"Image store: {report}")
