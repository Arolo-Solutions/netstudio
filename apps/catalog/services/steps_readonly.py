"""The collapsed line of a step, for every page that lists steps: the verb, the label, the request
or the command, the values it keeps and its options. One place for it: the read-only steps (a pack
read from Git, the folder preview of a pack source, ``pack/partials/steps_readonly.html``) and the
steps editor of the stack and pack pages, which gets the lines of the steps it holds from the
page and from the live check (``step_lines``) and only draws them, with the runs it folds
(``folds``) and the count of its toolbar (``count_text``).
"""

import json
import re
from typing import Any

from apps.catalog.services import pack_groups
from apps.catalog.services.step_text import join_command

#: The verbs of the steps that are not requests, and their colour (``se-verb--<class>``); a
#: request has its method as verb and class.
_VERBS = {"wait": ("WAIT", "WAIT"), "exec": ("EXEC", "RUN"), "foreach": ("FOR EACH", "LOOP")}
#: A value a step reads from a value an earlier one kept.
_CAPTURE = re.compile(r"\$\{capture:([^}]+)\}")


def _short_container(value: str) -> str:
    """``${node:collector}`` reads ``collector``."""
    value = str(value or "")
    return value[7:-1] if value.startswith("${node:") and value.endswith("}") else value


def _command(step: dict) -> str:
    """The text of a command step."""
    if isinstance(step.get("command"), str):
        return step["command"].strip()
    cmd = step.get("cmd")
    return join_command(cmd) if isinstance(cmd, list) else ""


def _first_line(text: str, size: int = 80) -> str:
    """The first line with text, without a continuation, cut to ``size``."""
    line = next((line for line in text.splitlines() if line.strip()), "")
    line = line.rstrip().removesuffix("\\").strip()
    return line if len(line) <= size else line[: size - 1] + "…"


def _line(step: dict) -> dict[str, Any]:
    """The verb, label and detail of the collapsed line of ``step``."""
    kind = step.get("type")
    count = len(step.get("steps") or [])
    verb, verb_class = _VERBS.get(kind, _VERBS["foreach"])
    if kind == "wait":
        timeout = f" · up to {step['timeout']} s" if step.get("timeout") else ""
        detail = f"{step.get('container') or ''}{timeout}"
    elif kind == "exec":
        detail = _first_line(_command(step))
        if step.get("container"):
            detail = f"{_short_container(step['container'])} $ {detail}"
    elif kind == "http":
        verb = verb_class = str(step.get("method") or "GET").upper()
        detail = str(step.get("path") or "")
    else:
        detail = f"for each router of the lab · {count} step{'' if count == 1 else 's'}"
    label = step.get("name") or ("For each router" if kind == "foreach" else "")
    return {
        "verb": verb,
        "verb_class": verb_class,
        "label": label or detail,
        "detail": detail if label else "",
        "mono": not label,
    }


def _chips(step: dict) -> list[dict[str, str]]:
    """The values a step keeps and its options, as the chips of its line."""
    chips = []
    for keep in step.get("keep") or []:
        if isinstance(keep, dict) and keep.get("name"):
            source = {"stdout": " ← output", "stderr": " ← errors"}.get(keep.get("from"), "")
            chips.append(
                {"text": keep["name"] + source, "kind": "secret" if keep.get("secret") else "keep"}
            )
    if step.get("file"):
        chips.append({"text": f"file: {step['file']}", "kind": "opt"})
    if step.get("allow_failure"):
        chips.append({"text": "failure allowed", "kind": "opt"})
    if step.get("skip_if_kept"):
        chips.append({"text": f"skip if {step['skip_if_kept']} kept", "kind": "opt"})
    if step.get("auth") == "none":
        chips.append({"text": "no auth", "kind": "opt"})
    return chips


def _editor_chips(step: dict) -> list[dict[str, str]]:
    """The chips the editor adds to a line: the statuses accepted besides 2xx, and the values
    kept by an earlier step that this one reads (``${capture:name}``)."""
    chips = []
    accept = step.get("accept")
    if isinstance(accept, list) and accept:
        chips.append({"text": "accepts " + ", ".join(str(code) for code in accept), "kind": "opt"})
    text = json.dumps(
        [step.get("body") or "", step.get("path") or "", step.get("cmd") or [], step.get("command")]
    )
    for name in dict.fromkeys(_CAPTURE.findall(text)):
        chips.append({"text": f"uses {name}", "kind": "use"})
    return chips


def _tabs(step: dict) -> dict[str, str]:
    """The words on the tabs of an open request (Body, Authentication, Accepted, Keep,
    Options): what it sends, how it signs in, the statuses it accepts, the values it keeps,
    whether an option is set. ``auth`` is also the choice the Authentication list shows."""
    if step.get("type") != "http":
        return {}
    accept = step.get("accept")
    accepted = ", ".join(str(code) for code in accept) if isinstance(accept, list) else ""
    if step.get("auth") == "none":
        auth = "none"
    else:
        auth = "basic" if step.get("basic") else "custom" if step.get("auth") else "sequence"
    keep = step.get("keep")
    return {
        "body": "file" if step.get("file") else "text" if step.get("body") else "none",
        "auth": auth,
        "accept": f"2xx, {accepted}" if accepted else "2xx",
        "keep": str(len(keep) if isinstance(keep, list) else 0),
        "options": "set" if step.get("allow_failure") or step.get("skip_if_kept") else "",
    }


def step_lines(steps: Any, prefix: str = "steps") -> dict[str, dict[str, Any]]:
    """The collapsed line of each step of ``steps``, by its place as the live check names it
    (``steps[2]``, ``steps[2].steps[0]``): ``{verb, verb_class, label, detail, mono, chips}``,
    with what the open step shows: the prompt of the terminal of a command (``prompt``) and the
    words on the tabs of a request (``tabs``)."""
    out: dict[str, dict[str, Any]] = {}
    for index, step in enumerate(steps if isinstance(steps, list) else []):
        if not isinstance(step, dict):
            continue
        path = f"{prefix}[{index}]"
        prompt = (
            f"{_short_container(step.get('container'))} $" if step.get("type") == "exec" else ""
        )
        out[path] = {
            **_line(step),
            "chips": _chips(step) + _editor_chips(step),
            "prompt": prompt,
            "tabs": _tabs(step),
        }
        if step.get("type") == "foreach":
            out |= step_lines(step.get("steps"), f"{path}.steps")
    return out


#: Requests in a row to the same method and path from which the editor folds them into one line.
FOLD_SIZE = 3


def _signature(step: Any) -> str | None:
    """What the requests of a run share: the method and the path; none for another step."""
    if not isinstance(step, dict) or step.get("type") != "http":
        return None
    return f"{str(step.get('method') or 'GET').upper()} {step.get('path') or ''}"


def _first_word(step: dict) -> str:
    """The first word of the label of ``step`` ("Transform", "MIB", "Model")."""
    return re.split(r"\s+", str(step.get("name") or ""))[0]


def _fold(part: list[dict], start: int) -> dict[str, Any]:
    """The line of the run ``part``, which starts at ``start``: its verb, ``3 × Model``, the
    path and the names of the steps without the word their labels share."""
    words = [_first_word(step) for step in part]
    word = words[0] if words[0] and all(w == words[0] for w in words) else ""
    names = [str(s.get("name") or s.get("file") or "") for s in part]
    names = [name[len(word) :].strip() if word else name for name in names if name]
    method = str(part[0].get("method") or "GET").upper()
    path = str(part[0].get("path") or "")
    return {
        "start": start,
        "end": start + len(part) - 1,
        "verb": method,
        "verb_class": method,
        "title": f"{len(part)} × {word or 'request'}",
        "detail": path + (f" · {', '.join(names)}" if names else ""),
        "chip": f"show {len(part)}",
    }


def _group_fold(part: list[dict], start: int, name: str) -> dict[str, Any]:
    """The line of the run ``part`` that shares the ``group`` ``name``: the verb of its first
    step, the name as title, the labels of its steps."""
    first = _line(part[0])
    labels = [str(s.get("name") or s.get("file") or "") for s in part]
    return {
        "start": start,
        "end": start + len(part) - 1,
        "verb": first["verb"],
        "verb_class": first["verb_class"],
        "title": name,
        "detail": ", ".join(label for label in labels if label),
        "chip": f"show {len(part)}",
        "origin": "pack",
    }


def _mark(step: Any, top: bool) -> tuple:
    """What a step shares with the steps of its run (the rule of ``pack_groups.entries``):
    ``("pack", group)`` for a top-level step with a ``group``, ``("request", method path)``
    for a request, ``()`` for any other step (a loop among them), which is never folded."""
    if not isinstance(step, dict) or step.get("type") == "foreach":
        return ()
    if top and (group := pack_groups.group_of(step)):
        return ("pack", group)
    signature = _signature(step)
    return ("request", signature) if signature else ()


def folds(steps: Any, prefix: str = "steps") -> dict[str, list[dict[str, Any]]]:
    """The runs the editor folds into one line, by the place of their list (``steps``,
    ``steps[2].steps``): ``[{start, end, verb, verb_class, title, detail, chip, origin}]``.
    Every list is named, an empty one too.

    The rule of the pack pages (``pack_groups.entries``): top-level steps in a row with the same
    ``group`` fold first, two or more, titled by that name (``origin`` ``"pack"``); otherwise
    ``FOLD_SIZE`` requests or more in a row to the same method and path (the transforms, MIBs
    and models of a pack, ``origin`` ``"request"``), in loops too. A loop is never folded in
    and ends the run before it; a step with a ``group`` never joins a run of requests."""
    items = steps if isinstance(steps, list) else []
    top = prefix == "steps"
    runs: list[dict[str, Any]] = []
    index = 0
    while index < len(items):
        mark = _mark(items[index], top)
        end = index
        while mark and end + 1 < len(items) and _mark(items[end + 1], top) == mark:
            end += 1
        size = end - index + 1
        if mark and mark[0] == "pack" and size >= 2:
            runs.append(_group_fold(items[index : end + 1], index, mark[1]))
        elif mark and mark[0] == "request" and size >= FOLD_SIZE:
            runs.append({**_fold(items[index : end + 1], index), "origin": "request"})
        index = end + 1
    out = {prefix: runs}
    for index, step in enumerate(items):
        if isinstance(step, dict) and step.get("type") == "foreach":
            out |= folds(step.get("steps"), f"{prefix}[{index}].steps")
    return out


def _fields(step: dict) -> list[dict[str, Any]]:
    """What the step does, field by field: ``{label, value, block}`` (``block`` for a text shown
    as it is written)."""
    out: list[dict[str, Any]] = []

    def add(label: str, value: Any, block: bool = False) -> None:
        if value not in (None, "", [], {}):
            out.append({"label": label, "value": value, "block": block})

    kind = step.get("type")
    if kind in ("wait", "exec"):
        add("Container", step.get("container"))
    if kind == "wait":
        add("Timeout", f"{step['timeout']} s" if step.get("timeout") else "")
    if kind == "exec":
        add("Command", _command(step), block=True)
    if kind == "http":
        add("Request", f"{str(step.get('method') or 'GET').upper()} {step.get('path') or ''}")
        add("Body", step.get("body"), block=True)
        add("File of a pack", step.get("file"))
        add("Content type", step.get("content_type"))
        add("Form field", step.get("field"))
        auth = step.get("auth")
        basic = step.get("basic")
        if auth == "none":
            add("Authentication", "none on this call")
        elif isinstance(basic, dict):
            add("Authentication", f"basic, user {basic.get('user', '')}")
        elif auth:
            add("Authentication", auth)
        accept = step.get("accept")
        if isinstance(accept, list) and accept:
            add("Accepted besides 2xx", ", ".join(str(code) for code in accept))
    keeps = [
        f"{k.get('name')} ← {k.get('from')}" + (" (secret)" if k.get("secret") else "")
        for k in step.get("keep") or []
        if isinstance(k, dict)
    ]
    add("Keep", ", ".join(keeps))
    add("Skip if kept", step.get("skip_if_kept"))
    if step.get("allow_failure"):
        add("A failure", "does not stop the sequence")
    example = step.get("example")
    if example:
        add("Example answer", example if isinstance(example, str) else json.dumps(example), True)
    return out


def rows(steps: Any, prefix: str = "") -> list[dict[str, Any]]:
    """The read-only rows of ``steps``: ``{number, type, line, chips, fields, children}``."""
    out = []
    for index, step in enumerate(steps if isinstance(steps, list) else [], start=1):
        if not isinstance(step, dict):
            continue
        number = f"{prefix}{index}"
        out.append(
            {
                "number": number,
                "type": step.get("type") or "",
                "line": _line(step),
                "chips": _chips(step),
                "fields": _fields(step),
                "children": rows(step.get("steps"), f"{number}.")
                if step.get("type") == "foreach"
                else [],
            }
        )
    return out


def count(steps: Any) -> int:
    """The number of steps, those of the loops included."""
    items = steps if isinstance(steps, list) else []
    return sum(1 + count(step.get("steps")) for step in items if isinstance(step, dict))


def count_text(steps: Any) -> str:
    """``3 steps``: the steps, those of the loops included (the toolbar of the editor)."""
    total = count(steps)
    return f"{total} step{'' if total == 1 else 's'}"


def sections(by_stack: dict[str, list]) -> list[dict[str, Any]]:
    """One block per stack of a pack: ``[{"slug", "name", "rows", "count"}]``, in the
    order of the Templates page (the database does not keep the order of ``pack.json``), a slug
    unknown to it last; the name is the stack's, else its slug. ``count``: top-level steps."""
    from apps.catalog.models import Stack

    known = list(Stack.objects.filter(slug__in=list(by_stack)).arolo_first())
    names = {stack.slug: stack.name for stack in known}
    order = [stack.slug for stack in known] + sorted(set(by_stack) - set(names))
    return [
        {
            "slug": slug,
            "name": names.get(slug, slug),
            "rows": rows(by_stack[slug]),
            "count": len(by_stack[slug] or []),
        }
        for slug in order
    ]
