"""The steps of a stack instance as a few lines, with what its last provisioning did to each.

The Packs tab of a lab shows one card per instance, in the order the instances run: the steps
of its stack, then the section of each pack it receives, each folded into lines by the rule of
the pack page (``pack_groups.entries``: requests to the same path, a loop, a step alone). A
line takes the status of the steps of the last run that fall in it: failed when one failed,
done when one did something, already there when every one was skipped, nothing when none ran.

Pure functions on plain lists and dicts (the step definitions, the ``entries`` of
``provision.provisioned``): no database, so the rule is tested without a lab.
"""

from typing import Any

from apps.catalog.services import pack_groups

#: What a step status is called for a reader (as ``provision.STATUS_WORDS``).
WORDS = {"ok": "done", "skipped": "already there", "failed": "failed"}


def run_order(names: list[str], reads: dict[str, list[str]]) -> list[str]:
    """``names`` in the order the instances run: an instance that reads values of others
    (``reads``: name -> the names it reads) comes after them, the rest by name. Names read but
    not in ``names`` are ignored; a cycle falls back to name order for what is left."""
    left = sorted(names)
    known = set(left)
    done: list[str] = []
    while left:
        ready = next(
            (name for name in left if all(r in done for r in reads.get(name, []) if r in known)),
            left[0],
        )
        done.append(ready)
        left.remove(ready)
    return done


def outcome(statuses: list[str]) -> str:
    """The status of a line from the statuses of its steps in the last run: ``failed``, ``ok``,
    ``skipped`` (every one already there) or '' (none ran)."""
    found = {status for status in statuses if status}
    if "failed" in found:
        return "failed"
    if "ok" in found:
        return "ok"
    return "skipped" if found else ""


def _top(index: str) -> int | None:
    """The step number an entry index starts with (``26`` of ``26.3``); None for an index that
    is no step of the sequence (``fw-1.2``, a node phase)."""
    head = str(index or "").split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _shift(number: str, offset: int) -> str:
    """A local number (``3``, ``3.2``) moved by ``offset`` at its first level (``8.2``)."""
    head, _, rest = str(number).partition(".")
    return f"{int(head) + offset}.{rest}" if rest else str(int(head) + offset)


def _unique(values) -> list:
    """``values`` in order, each once."""
    seen: list = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


def _fallback(step: dict) -> str:
    """A name for a step written without one, as the daemon logs it."""
    kind = str(step.get("type") or "")
    if kind == "http":
        return f"{str(step.get('method') or 'GET').upper()} {step.get('path') or ''}".strip()
    if kind == "wait":
        return f"wait {step.get('container') or ''}".strip()
    if kind == "foreach":
        return f"For each {step.get('each') or 'item'}"
    return kind or "Step"


def _named(name: str, ran: list[dict], step: dict) -> str:
    """The name of a step: as written, else as the last run called it, else from its type."""
    return name or next((e["name"] for e in ran if e.get("name")), "") or _fallback(step)


def lines(slug: str, steps: list, offset: int, entries: list[dict]) -> list[dict[str, Any]]:
    """The lines of ``steps`` (one section, numbered from ``offset + 1`` in the sequence of the
    instance) with what the last run did (``entries``: index, name, item, status).

    Each line: ``kind`` (step, group, loop), ``numbers`` and ``start``/``end`` in the sequence,
    ``title``, ``count`` (steps it folds), ``status`` and ``word``, ``note`` (the small text of
    the card), ``open`` (it holds a failure), ``rows`` (the steps of a group, or of a loop with
    their numbers ``26.1``) and, for a loop, ``items`` (the routers it ran for) and ``matrix``
    (one row per inner step, one status per item).
    """
    by_top: dict[int, list[dict]] = {}
    for entry in entries:
        top = _top(entry.get("index", ""))
        if top is not None:
            by_top.setdefault(top, []).append(entry)
    out = []
    for line in pack_groups.entries(slug, steps, {}):
        # "7" or "7–8", local to the section (a loop is numbered as one step).
        parts = str(line["numbers"]).split("–")
        first, last = int(parts[0]) + offset, int(parts[-1]) + offset
        ran = [e for top in range(first, last + 1) for e in by_top.get(top, [])]
        status = outcome([e.get("status", "") for e in ran])
        item = {
            "kind": line["kind"],
            "start": first,
            "end": last,
            "numbers": str(first) if first == last else f"{first}–{last}",
            "title": line["title"],
            "count": line["count"],
            "status": status,
            "word": WORDS.get(status, ""),
            "open": status == "failed",
            "rows": [],
            "items": [],
            "matrix": [],
            "each": line.get("each", ""),
        }
        if line["kind"] == "loop":
            itself = [e for e in ran if e.get("index") == str(first)]
            loop_step = {"type": "foreach", "each": item["each"]}
            item["title"] = _named(line["title"], itself, loop_step)
            item["items"] = _unique(
                e.get("item") or "" for e in ran if "." in str(e.get("index", ""))
            )
            for row in line["rows"]:
                number = _shift(row["number"], offset)
                mine = [e for e in ran if e.get("index") == number]
                cells = [
                    outcome([e.get("status", "") for e in mine if (e.get("item") or "") == it])
                    for it in item["items"]
                ]
                item["matrix"].append(
                    {
                        "number": number,
                        "name": _named(row["name"], mine, row["step"]),
                        "status": outcome([e.get("status", "") for e in mine]),
                        "cells": cells,
                    }
                )
            item["rows"] = item["matrix"]
        else:
            for row in line["rows"]:
                number = _shift(row["number"], offset)
                mine = [e for e in ran if e.get("index") == number]
                status_row = outcome([e.get("status", "") for e in mine])
                item["rows"].append(
                    {
                        "number": number,
                        "name": _named(row["name"], mine, row["step"]),
                        "status": status_row,
                        "word": WORDS.get(status_row, ""),
                    }
                )
            if line["kind"] == "step":
                item["title"] = item["rows"][0]["name"]
        item["note"] = _note(item)
        out.append(item)
    return out


def _note(line: dict) -> str:
    """The small text at the end of a line of the card: ``already there``, ``6 × 3 routers``
    for a loop that ran, the number of steps a group folds."""
    if line["status"] == "skipped":
        return WORDS["skipped"]
    if line["kind"] == "loop" and line["items"]:
        many = len(line["items"])
        noun = line["each"] or "items"
        if many == 1 and noun.endswith("s"):
            noun = noun[:-1]
        return f"{line['count']} × {many} {noun}"
    return str(line["count"]) if line["count"] > 1 else ""


def blocks(
    slug: str, own: list, packs: list[tuple[str, list]], entries: list[dict]
) -> list[dict[str, Any]]:
    """The blocks of an instance in the order they run: its stack (``own`` steps, numbered from
    1) then each pack it receives (``packs``: name, steps of its section), each after the
    previous one. A block: ``title``, ``pack`` (False for the stack), ``start``, ``end``,
    ``steps``, ``lines``, ``status`` and ``open`` (a line failed)."""
    out = []
    offset = 0
    for title, steps, is_pack in [("Stack", own, False)] + [(n, s, True) for n, s in packs]:
        steps = steps if isinstance(steps, list) else []
        found = lines(slug, steps, offset, entries)
        out.append(
            {
                "title": title,
                "pack": is_pack,
                "start": offset + 1,
                "end": offset + len(steps),
                "steps": len(steps),
                "lines": found,
                "open": any(line["open"] for line in found),
            }
        )
        offset += len(steps)
    return out


def orphans(entries: list[dict], total: int) -> list[dict]:
    """The entries of the last run that fall in no line: a node phase (``fw-1.2``) or a step
    past the ``total`` steps of today (the packs changed since). Shown as they ran."""
    return [
        entry
        for entry in entries
        if (top := _top(entry.get("index", ""))) is None or not 1 <= top <= total
    ]


def bar(blocks_: list[dict]) -> dict[str, int]:
    """The two parts of the thin bar of a card: steps of the stack, steps of the packs."""
    own = sum(block["steps"] for block in blocks_ if not block["pack"])
    packs = sum(block["steps"] for block in blocks_ if block["pack"])
    return {"own": own, "packs": packs, "total": own + packs}
