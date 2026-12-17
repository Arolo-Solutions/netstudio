"""``manage.py seed_packs``: load the packs of ``dev/packs/`` (one folder per pack).

Idempotent: run it again to refresh the files. The first pack is ``demo_vpn`` (a demo kit of the
Collector: five models, the transforms and four MIBs).
"""

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.catalog.services.pack_seed import load_pack_dir

DESCRIPTIONS = {
    "demo_vpn": "Demo kit for the Collector: VPN models, transforms and MIBs.",
    "maestro_examples": "Maestro example models (interface description, L3VPN).",
}


#: The stacks a shipped pack is written for.
STACKS = {"demo_vpn": ["prelude-collector"], "maestro_examples": ["prelude-maestro"]}


class Command(BaseCommand):
    """Load the packs of the repository."""

    help = "Load the packs of dev/packs/ (or --dir) as catalog packs."

    def add_arguments(self, parser) -> None:
        """``--dir``: the folder that holds one folder per pack."""
        parser.add_argument("--dir", default=str(Path(settings.BASE_DIR) / "dev" / "packs"))

    def handle(self, *args, **options) -> None:
        """Load every pack folder, print one line each."""
        root = Path(options["dir"])
        if not root.is_dir():
            raise CommandError(f"No packs folder at {root}.")
        for directory in sorted(p for p in root.iterdir() if p.is_dir()):
            pack = load_pack_dir(
                directory,
                description=DESCRIPTIONS.get(directory.name, ""),
                stacks=STACKS.get(directory.name),
            )
            self.stdout.write(f"{pack.name}: {pack.files.count()} files")
