"""How the files and steps of a pack fit together, for the pack page and the stack page.

The pack page lists the files grouped by the request that sends them (the models to
``/api/v1/models/0/import``, the MIBs to ``/api/v1/snmp/mibs/upload``), with the step that sends
each one, and the files no step sends. The stack page sums up each applied pack in a few words
("4 × Transform", "for each router: Subscriptions") and says at which step its own steps start.
Read only: nothing here changes a pack.
"""

import json
import re
from typing import Any

from apps.catalog.models import Pack, Stack, StackPack
from apps.catalog.services import packs

_FILE_REF = re.compile(r"\$\{file(?:json)?:([^}]+)\}")


def _walk(steps: Any, prefix: str = ""):
    """Yield ``(number, step)`` for each step, ``"3"`` at the top and ``"14.2"`` in a loop."""
    for index, step in enumerate(steps if isinstance(steps, list) else [], start=1):
        if not isinstance(step, dict):
            continue
        number = f"{prefix}{index}"
        yield number, step
        if step.get("type") == "foreach":
            yield from _walk(step.get("steps"), f"{number}.")


def _files_of(step: dict) -> list[str]:
    """The files of the pack ``step`` reads: the one it sends, those its body or command name."""
    names = [step["file"]] if step.get("file") else []
    text = str(step.get("body") or "") + " ".join(str(a) for a in step.get("cmd") or [])
    text += str(step.get("command") or "")
    for name in _FILE_REF.findall(text):
        if name not in names:
            names.append(name)
    return names


def _request(step: dict) -> tuple[str, str]:
    """``(verb, target)`` of a step, as the steps editor colours it."""
    kind = step.get("type")
    if kind == "http":
        return str(step.get("method") or "GET").upper(), str(step.get("path") or "")
    if kind == "exec":
        return "EXEC", "command"
    return str(kind or "").upper(), ""


#: Keys of an http step the Steps tab shows in their own row; the others go under "Other".
_HTTP_SHOWN = {"type", "name", "method", "path", "accept", "body"}


def http_detail(step: dict) -> dict[str, Any]:
    """What the Steps tab shows of an opened http step: the request, the
    answers accepted (2xx and the codes of ``accept``), the body indented when it is JSON (as
    written otherwise, e.g. a ``${filejson:...}``) and the other keys as JSON."""
    verb, target = _request(step)
    body = step.get("body")
    if isinstance(body, str):
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            body = json.dumps(parsed, indent=2, ensure_ascii=False)
    elif body is not None:
        body = json.dumps(body, indent=2, ensure_ascii=False)
    accept = step.get("accept") or []
    other = {k: v for k, v in step.items() if k not in _HTTP_SHOWN}
    return {
        "verb": verb,
        "target": target,
        "accept": ["2xx"]
        + [str(code) for code in (accept if isinstance(accept, list) else [accept])],
        "body": body or "",
        "other": json.dumps(other, indent=2, ensure_ascii=False) if other else "",
    }


def _first_word(names: list[str]) -> str:
    """The word every label starts with ("Model", "MIB"), or ''."""
    words = [str(n or "").split(" ", 1)[0] for n in names]
    return words[0] if words and words[0] and all(w == words[0] for w in words) else ""


def file_groups(pack: Pack, steps: Any = None) -> dict[str, Any]:
    """The files of the current version of ``pack``, grouped by the request that sends them.

    ``steps``: the steps being edited (the steps editor), else the stored ones. Returns
    ``{"groups": [{"verb", "path", "word", "steps", "files": [{file, step, label}]}],
    "unused": [files], "total": n}``; a file read by several steps shows under the first.
    """
    version = packs.current_version(pack)
    if version is None:
        return {"groups": [], "unused": [], "total": 0}
    files = {f.name: f for f in version.files.all()}
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    placed: set[str] = set()
    for number, step in _walk(version.all_steps() if steps is None else steps):
        for name in _files_of(step):
            if name in placed or name not in files:
                continue
            placed.add(name)
            verb, path = _request(step)
            group = groups.setdefault(
                (verb, path), {"verb": verb, "path": path, "files": [], "steps": []}
            )
            group["files"].append(
                {"file": files[name], "step": number, "label": step.get("name") or ""}
            )
            group["steps"].append(number)
    out = []
    for group in groups.values():
        group["word"] = _first_word([e["label"] for e in group["files"]])
        out.append(group)
    unused = [f for name, f in sorted(files.items()) if name not in placed]
    return {"groups": out, "unused": unused, "total": len(files)}


def step_summary(steps: Any) -> list[dict[str, str]]:
    """A few words per run of similar top-level steps: ``4 × Transform`` for four requests in a
    row to the same path, ``for each router: Subscriptions · 11 steps`` for a loop."""
    out: list[dict[str, str]] = []
    run: list[dict] = []

    def flush() -> None:
        if not run:
            return
        verb, path = _request(run[0])
        word = _first_word([s.get("name") or "" for s in run])
        if len(run) == 1:
            text = run[0].get("name") or f"{verb} {path}".strip()
        else:
            text = f"{len(run)} × {word or path or verb}"
        out.append({"text": text, "kind": "post" if verb != "EXEC" else "run"})
        run.clear()

    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        if step.get("type") == "foreach":
            flush()
            inner = len(step.get("steps") or [])
            name = step.get("name") or "steps"
            out.append(
                {
                    "text": f"each router: {name} · {inner} step{'s' if inner != 1 else ''}",
                    "kind": "loop",
                }
            )
            continue
        if run and _request(run[-1]) != _request(step):
            flush()
        run.append(step)
    flush()
    return out


def _count(steps: Any) -> int:
    """Top-level steps of a sequence (the numbers the editor shows)."""
    return len(steps) if isinstance(steps, list) else 0


def where_it_runs(pack: Pack) -> list[dict[str, Any]]:
    """For each stack ``pack`` is written for: whether it applies it and the numbers its steps
    take there (after the steps of the stack and of the packs before it). A stack that does not
    apply it says where it would land: after everything it applies now."""
    out = []
    for stack in pack.for_stacks.order_by("name"):
        steps = _count(_steps_of(pack, stack))
        links = list(StackPack.objects.filter(stack=stack).select_related("pack"))
        start = _count(stack.steps) + 1
        applied = False
        for link in links:
            if link.pack_id == pack.pk:
                applied = True
                break
            start += _count(_steps_of(link.pack, stack))
        out.append(
            {
                "stack": stack,
                "applied": applied,
                "start": start,
                "end": start + steps - 1,
                "stack_steps": _count(stack.steps),
            }
        )
    return out


def _steps_of(pack: Pack, stack: Stack) -> list:
    """The steps an instance of ``stack`` runs from the current version of ``pack``."""
    version = packs.current_version(pack)
    return version.steps_for(stack) if version is not None else []


def file_table(version, names: dict[str, str], wanted: dict[str, str]) -> dict[str, Any]:
    """The files of ``version`` for the Files table of a Git pack page, with what to
    filter each column by.

    Each row: the file, its ``folder`` (``""`` at the top of ``files/``) and the stacks whose
    section sends it (``names``: slug to stack name). ``wanted``: ``name`` (part of the name,
    any case), ``folder`` and ``stack`` (a slug, or ``"none"``: sent by no step). Returns
    ``{"rows", "total", "folders", "stacks", "wanted", "filtered"}``.
    """
    senders: dict[str, list[str]] = {}
    for slug, steps in version.all_sections.items():
        for _, step in _walk(steps):
            for file_name in _files_of(step):
                if slug not in senders.setdefault(file_name, []):
                    senders[file_name].append(slug)
    rows = []
    for file in sorted(version.files.all(), key=lambda f: f.name):
        folder = file.name.rsplit("/", 1)[0] if "/" in file.name else ""
        slugs = senders.get(file.name, [])
        rows.append(
            {
                "file": file,
                "folder": folder,
                "stacks": [{"slug": s, "name": names.get(s, s)} for s in slugs],
                "slugs": slugs,
            }
        )
    folders = sorted({row["folder"] for row in rows})
    stacks = sorted(
        {s for row in rows for s in row["slugs"]}, key=lambda slug: names.get(slug, slug)
    )
    text = (wanted.get("name") or "").strip().lower()
    folder = wanted.get("folder")
    stack = wanted.get("stack") or ""
    shown = [
        row
        for row in rows
        if (not text or text in row["file"].name.lower())
        and (folder is None or folder == "*" or row["folder"] == folder)
        and (not stack or (stack == "none" and not row["slugs"]) or stack in row["slugs"])
    ]
    return {
        "rows": shown,
        "total": len(rows),
        "folders": folders,
        "choices": {
            "folder": [("*", "All folders")]
            + [(f, f"files/{f}/" if f else "files/") for f in folders],
            "stack": [("", "All")] + [(s, names.get(s, s)) for s in stacks] + [("none", "No step")],
        },
        "stacks": [{"slug": s, "name": names.get(s, s)} for s in stacks],
        "wanted": {"name": wanted.get("name") or "", "folder": folder, "stack": stack},
        "filtered": len(shown) != len(rows),
    }


STEP_TYPES = {"http": "Request", "exec": "Command", "wait": "Wait", "foreach": "For each"}


def step_row(slug: str, number: str, step: dict, names: dict[str, str]) -> dict[str, Any]:
    """What the Steps tab shows of one step of the section ``slug``: its number (``14.2`` in a
    loop), type, name, request (verb and target), the files it sends, the values it keeps and,
    opened, the request of an http step or its JSON."""
    verb, target = _request(step)
    keeps = step.get("keep") or []
    return {
        "number": number,
        "key": f"{slug}-{number.replace('.', '-')}",
        "json": json.dumps(step, indent=2, ensure_ascii=False),
        "http": http_detail(step) if step.get("type") == "http" else None,
        "depth": number.count("."),
        "slug": slug,
        "stack": names.get(slug, slug),
        "type": str(step.get("type") or ""),
        "type_label": STEP_TYPES.get(step.get("type"), str(step.get("type") or "")),
        "name": str(step.get("name") or ""),
        "verb": verb,
        "target": target,
        "files": _files_of(step),
        "keeps": [k.get("name") for k in keeps if isinstance(k, dict)],
        "step": step,
    }


def steps_table(version, names: dict[str, str], wanted: dict[str, str]) -> dict[str, Any]:
    """The steps of ``version`` as one table for the Steps tab of a Git pack page,
    with what to filter each column by.

    One row per step, the steps inside a loop under it (``depth`` 1, number ``14.2``): the stack
    of its section, its type, name, request (verb and target), the files it sends and the
    values it keeps. ``wanted``: ``stack`` (a slug), ``type``, ``name`` (part of it, any case),
    ``file`` (``"yes"``: sends a file, ``"no"``: none), ``loops`` (``"0"``: hide the steps
    inside loops). Returns ``{"rows", "total", "stacks", "types", "wanted", "filtered"}``.
    """
    rows = [
        step_row(slug, number, step, names)
        for slug, steps in version.all_sections.items()
        for number, step in _walk(steps)
    ]
    order = {slug: i for i, slug in enumerate(names)}
    rows.sort(key=lambda r: (order.get(r["slug"], 99), [int(n) for n in r["number"].split(".")]))
    stack = wanted.get("stack") or ""
    kind = wanted.get("type") or ""
    text = (wanted.get("name") or "").strip().lower()
    with_file = wanted.get("file") or ""
    loops = wanted.get("loops") != "0"
    shown = [
        row
        for row in rows
        if (not stack or row["slug"] == stack)
        and (not kind or row["type"] == kind)
        and (not text or text in row["name"].lower() or text in row["target"].lower())
        and (not with_file or (with_file == "yes") == bool(row["files"]))
        and (loops or not row["depth"])
    ]
    stacks = []
    for row in rows:
        if row["slug"] not in [s["slug"] for s in stacks]:
            stacks.append({"slug": row["slug"], "name": row["stack"]})
    types = sorted({row["type"] for row in rows})
    return {
        "rows": shown,
        "total": len(rows),
        "stacks": stacks,
        "types": [{"value": t, "label": STEP_TYPES.get(t, t)} for t in types],
        "choices": {
            "stack": [("", "All stacks")] + [(s["slug"], s["name"]) for s in stacks],
            "type": [("", "All types")] + [(t, STEP_TYPES.get(t, t)) for t in types],
            "file": [("", "All"), ("yes", "Sends a file"), ("no", "No file")],
        },
        "wanted": {
            "stack": stack,
            "type": kind,
            "name": wanted.get("name") or "",
            "file": with_file,
            "loops": "1" if loops else "0",
        },
        "filtered": len(shown) != len(rows),
    }
