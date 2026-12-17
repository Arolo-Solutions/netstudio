"""Load a pack from a folder of the repository (``dev/packs/<name>/``).

Every file of the folder becomes a ``PackFile`` named by its path in the folder, except the
``steps.json`` (the steps of the pack) and the ``setup.sh`` of the original kit (a script, not
data). The command is idempotent: it replaces the bytes of the files that exist; the steps of
``steps.json`` are set only while the pack has none, so an administrator's edit is kept.
"""

import json
from pathlib import Path

from apps.catalog.models import Pack, Stack
from apps.catalog.services import packs

#: Files of a pack folder that are not pack files.
SKIPPED = {"steps.json", "setup.sh", "README.md"}


def load_pack_dir(
    directory: Path,
    name: str | None = None,
    description: str = "",
    stacks: list[str] | None = None,
) -> Pack:
    """Create or update the pack named ``name`` (the folder name) from ``directory``."""
    name = name or directory.name
    pack = Pack.objects.filter(name=name).first() or Pack(name=name)
    if description or not pack.pk:
        pack.description = description or pack.description
    steps_file = directory / "steps.json"
    if steps_file.is_file() and not pack.steps:
        pack.steps = json.loads(steps_file.read_text(encoding="utf-8"))
    packs.save_pack(pack)
    if stacks and not pack.for_stacks.exists():
        pack.for_stacks.set(Stack.objects.filter(slug__in=stacks))
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        relative = path.relative_to(directory).as_posix()
        if relative in SKIPPED:
            continue
        packs.put_file(pack, relative, path.read_bytes())
    return pack
