"""The page of a pack read from Git, in four tabs (``?tab=``).

What it does (``overview``: by stack, the lines its steps fold into, the labs, the files, the
source), Steps (the same lines opened on each step, by stack, with a search), Files (a filter
per column) and Versions (the versions read and the labs that apply each). The version shown is
chosen in the head of the page, on every tab (``?version=``); another one is read there too.
"""

from typing import Any

from apps.catalog.models import Pack
from apps.catalog.services import pack_git, pack_groups, pack_layout, pack_sources, packs

TABS = ("overview", "steps", "files", "versions")
#: Versions the menu of the head lists; the Versions tab has them all.
MENU_VERSIONS = 5


def repo_folder(pack: Pack, shown) -> str | None:
    """The web page of the folder of ``pack`` in its repository, at the version shown (else the
    default branch); None when the URL of the source gives none."""
    repo = pack_sources.repo_web(pack.source.url)
    if repo is None:
        return None
    ref = shown.commit if shown is not None else pack.source.default_ref
    return repo.tree(ref, pack.folder)


def versions_with_labs(versions: list, pins: list) -> list[dict]:
    """Each version read with the labs that apply it: pinned to its commit, or not pinned yet
    (they run the newest version read)."""
    newest = max(versions, key=lambda v: v.read_at) if versions else None
    return [
        {
            "version": v,
            "labs": [p.lab for p in pins if p.commit == v.commit or (not p.commit and v is newest)],
        }
        for v in versions
    ]


def context(pack: Pack, get) -> dict[str, Any]:
    """The context of the page of ``pack`` for the query ``get`` (tab, version, filters)."""
    from apps.labs.models import Lab, LabPack

    versions = list(pack.versions.exclude(commit="legacy").prefetch_related("files"))
    chosen = get.get("version", "")
    shown = next((v for v in versions if v.commit == chosen), versions[0] if versions else None)
    tab = get.get("tab", "overview")
    tab = tab if tab in TABS else "overview"
    tags, branches = pack_git.ref_names(pack.source)
    names, tones = packs.stack_tones()
    pins = list(LabPack.objects.filter(pack=pack).select_related("lab").order_by("lab__name"))
    page = {
        "pack": pack,
        "tab": tab,
        "usage": packs.usage(pack),
        "labs": list(Lab.objects.filter(pack_links__pack=pack).order_by("name")),
        "repo_folder": repo_folder(pack, shown),
        "summary": packs.section_summary(shown, names, tones),
        "versions": versions_with_labs(versions, pins),
        "shown": shown,
        "files": list(shown.files.all()) if shown else [],
        "tags": tags,
        "branches": branches,
    }
    found = pack_groups.sections(shown, names, tones)
    page["sections"] = found
    page["menu_versions"] = page["versions"][:MENU_VERSIONS]
    page["more_versions"] = max(0, len(versions) - MENU_VERSIONS)
    if shown is not None and tab == "overview":
        table = pack_layout.file_table(shown, names, {})
        page["unsent_files"] = [row["file"].name for row in table["rows"] if not row["slugs"]]
    if shown is not None and tab == "steps":
        stack = get.get("stack", "")
        stack = stack if any(section["slug"] == stack for section in found) else ""
        text = get.get("name", "")[:100]
        page["steps_wanted"] = {"stack": stack, "name": text}
        page["steps_shown"] = pack_groups.narrowed(found, stack, text)
        page["steps_filtered"] = bool(stack or text.strip())
    if shown is not None and tab == "files":
        wanted = {
            "name": get.get("name", "")[:100],
            "folder": get.get("folder"),
            "stack": get.get("stack", ""),
        }
        page["file_table"] = pack_layout.file_table(shown, names, wanted)
    return page
