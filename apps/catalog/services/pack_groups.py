"""The steps of a pack version folded into groups, for the page of a pack read from Git.

A section (the steps of one stack) reads as a few lines instead of one row per step: steps that
follow each other with the same ``group`` (a name the author of the pack sets on them) fold into
one group of that name, whatever their types; otherwise steps that follow each other with the
same request (method and path) fold into one group named by the words their names start with
("Transform", "MIB"); a loop folds the steps it repeats; any other step stays a line of its own.
Read only: nothing here changes a pack or the order its steps run in (``group`` is display only).
"""

from typing import Any

from apps.catalog.models import Stack
from apps.catalog.services import pack_layout


def shared_words(names: list[str]) -> str:
    """The words every name starts with ("Import model" of "Import model l3vpn" and "Import
    model ce-site"), without a trailing ``:`` or ``,``; '' when they share none."""
    split = [str(name or "").split() for name in names]
    if not split or not all(split):
        return ""
    shared = []
    for words in zip(*split, strict=False):
        if any(word != words[0] for word in words):
            break
        shared.append(words[0])
    return " ".join(shared).rstrip(":,")


def _unique(values) -> list:
    """``values`` in order, each once."""
    seen: list = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


def _entry(kind: str, rows: list[dict], title: str, **more: Any) -> dict[str, Any]:
    """One line of a section: a ``step``, a ``group`` of steps or a ``loop``, with its ``rows``
    (the steps it folds) and what they send and keep."""
    first = rows[0]
    numbers, key = first["number"], first["key"]
    if kind == "group":
        # Its own id: the first step it folds is shown under it, with the key of that step.
        numbers, key = f"{first['number']}–{rows[-1]['number']}", f"{first['key']}-group"
    return {
        "kind": kind,
        "key": key,
        "numbers": numbers,
        "title": title,
        "verb": first["verb"],
        "target": first["target"],
        "rows": rows,
        "files": _unique(name for row in rows for name in row["files"]),
        "keeps": _unique(name for row in rows for name in row["keeps"]),
        **more,
    }


def group_of(step: dict) -> str:
    """The ``group`` the author set on ``step``, stripped; '' when none (or not a name)."""
    group = step.get("group")
    return group.strip() if isinstance(group, str) else ""


def entries(slug: str, steps: Any, names: dict[str, str]) -> list[dict[str, Any]]:
    """The lines of the section ``slug``, in the order its steps run.

    Two steps or more in a row with the same ``group`` are a ``group`` titled by that name
    (``origin`` ``"pack"``), whatever their types; otherwise a run of two requests or more to
    the same method and path is a ``group`` (``origin`` ``"request"``). A ``foreach`` is a
    ``loop`` whose rows are the steps it repeats, with their own numbers (``22.3``): it is never
    folded into a group, its own ``group`` and those of its steps are not read, and it ends the
    run before it. The rest is one ``step`` per line. ``count`` is the number of steps a line
    folds.
    """
    out: list[dict[str, Any]] = []
    run: list[dict] = []
    # What the steps of ``run`` share: ("pack", name), ("request", verb, target) or ("one",).
    mark: tuple = ()

    def flush() -> None:
        if len(run) > 1 and mark[0] == "pack":
            out.append(_entry("group", list(run), mark[1], count=len(run), origin="pack"))
        elif len(run) > 1:
            title = shared_words([row["name"] for row in run])
            title = title or f"{run[0]['verb']} {run[0]['target']}".strip()
            out.append(_entry("group", list(run), title, count=len(run), origin="request"))
        else:
            out.extend(_entry("step", [row], row["name"], count=1) for row in run)
        run.clear()

    for index, step in enumerate(steps if isinstance(steps, list) else [], start=1):
        if not isinstance(step, dict):
            continue
        row = pack_layout.step_row(slug, str(index), step, names)
        if row["type"] == "foreach":
            flush()
            mark = ()
            inner = [
                pack_layout.step_row(slug, f"{index}.{n}", sub, names)
                for n, sub in enumerate(step.get("steps") or [], start=1)
                if isinstance(sub, dict)
            ]
            loop = _entry("loop", [row], row["name"], count=len(inner), each=step.get("each", ""))
            loop["rows"] = inner
            loop["files"] = _unique(name for r in inner for name in r["files"])
            loop["keeps"] = _unique(name for r in inner for name in r["keeps"])
            out.append(loop)
            continue
        if group := group_of(step):
            here: tuple = ("pack", group)
        elif row["type"] == "http":
            here = ("request", row["verb"], row["target"])
        else:
            here = ("one",)
        if not run or here != mark or here == ("one",):
            flush()
            mark = here
        run.append(row)
    flush()
    return out


def sections(version, names: dict[str, str], tones: dict[str, int]) -> list[dict[str, Any]]:
    """The sections of ``version`` in the order of the Templates page, each with its lines
    (``entries``), its number of steps, and where they run on an instance: after the steps of
    the stack (``after``), so from ``start`` to ``end``."""
    if version is None:
        return []
    all_sections = version.all_sections
    own = {
        slug: len(steps or [])
        for slug, steps in Stack.objects.filter(slug__in=all_sections).values_list("slug", "steps")
    }
    out = []
    for slug in sorted(all_sections, key=lambda s: (tones.get(s, 99), s)):
        steps = all_sections[slug]
        after = own.get(slug, 0)
        out.append(
            {
                "slug": slug,
                "name": names.get(slug, slug),
                "tone": tones.get(slug, 5),
                "steps": len(steps),
                "after": after,
                "start": after + 1,
                "end": after + len(steps),
                "entries": entries(slug, steps, names),
            }
        )
    return out


def narrowed(found: list[dict], stack: str, text: str) -> list[dict]:
    """``found`` (``sections``) kept to the section of ``stack`` (a slug, '' for all) and to the
    lines with a step whose name, path or file holds ``text`` (any case); a group or a loop
    keeps only the steps that match, and its title when the title itself matches."""
    text = text.strip().lower()
    out = []
    for section in found:
        if stack and section["slug"] != stack:
            continue
        if not text:
            out.append(section)
            continue
        kept = []
        for entry in section["entries"]:
            rows = [
                row
                for row in entry["rows"]
                if text in row["name"].lower()
                or text in row["target"].lower()
                or any(text in name.lower() for name in row["files"])
            ]
            if text in entry["title"].lower():
                rows = entry["rows"]
            if rows or (entry["kind"] == "loop" and text in entry["title"].lower()):
                kept.append({**entry, "rows": rows, "open": True})
        if kept:
            out.append({**section, "entries": kept})
    return out
