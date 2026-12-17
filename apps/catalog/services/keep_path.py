"""How a provisioning step reads a kept value from a JSON answer, for the Keep tester of the
steps editor (``POST /packs/step-keep``, ``pack/partials/step_keep.html``).

The daemon reads the path when the step runs (``daemon/internal/jobs/provision.go``,
``jsonPath``): ``read`` is the same rule, and the cases of ``tests/rules/keep-paths.json`` are
replayed by a Python test and a Go test, so the two cannot drift. A path is ``$`` then steps:
``.key``, ``[3]`` (an index) or ``[?key=value]`` (the first item of a list whose field ``key``
has the text ``value``). The value kept is text: a string as it is, a number as written, an
object or a list as compact JSON (keys sorted, as Go writes a map).
"""

import json
import re
from typing import Any

#: What the tester shows of a secret value.
SECRET_MASK = "••••••••"
_INDEX = re.compile(r"[+-]?\d+")


class Number(str):
    """A JSON number, kept as it is written in the answer (Go's ``json.Number``)."""


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def decode(text: str) -> Any:
    """Decode an answer as the daemon does: numbers kept as written; NaN and Infinity refused."""
    return json.loads(text, parse_int=Number, parse_float=Number, parse_constant=_refuse_constant)


def _string(value: str) -> str:
    """A JSON string as Go writes it (``<``, ``>``, ``&`` and the line separators escaped)."""
    text = json.dumps(value, ensure_ascii=False)
    for char, escaped in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        (" ", "\\u2028"),
        (" ", "\\u2029"),
    ):
        text = text.replace(char, escaped)
    return text


def _encode(value: Any) -> str:
    """Compact JSON of a decoded value, as Go's ``json.Marshal`` writes it."""
    if isinstance(value, Number):
        return str(value)
    if isinstance(value, str):
        return _string(value)
    if value is True or value is False:
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, list):
        return "[" + ",".join(_encode(item) for item in value) + "]"
    keys = sorted(value)
    return "{" + ",".join(f"{_string(key)}:{_encode(value[key])}" for key in keys) + "}"


def _scalar_text(value: Any) -> str:
    """The text of a string or a number ("" for anything else), what ``[?key=value]`` compares."""
    return str(value) if isinstance(value, str) else ""


def read(root: Any, path: str, guess: dict | None = None) -> tuple[str, bool]:
    """The text ``path`` reads in the decoded ``root``, and whether it is there.

    With ``guess`` (the tester), a ``[?key=${...}]`` whose value is only known when the step
    runs takes the first item that has ``key``; ``guess`` gets ``placeholder`` and ``matched``.
    """
    if not path.startswith("$"):
        return "", False
    current = root
    rest = path[1:]
    while rest:
        if rest[0] == ".":
            ends = [i for i in (rest.find(".", 1), rest.find("[", 1)) if i >= 0]
            key, rest = (rest[1 : min(ends)], rest[min(ends) :]) if ends else (rest[1:], "")
            if not isinstance(current, dict) or not key or key not in current:
                return "", False
            current = current[key]
        elif rest[0] == "[":
            end = rest.find("]")
            if end < 0:
                return "", False
            inside, rest = rest[1:end], rest[end + 1 :]
            if not isinstance(current, list):
                return "", False
            if inside.startswith("?"):
                key, sep, want = inside[1:].partition("=")
                if not sep or not key:
                    return "", False
                items = [item for item in current if isinstance(item, dict)]
                if guess is not None and "${" in want and "placeholder" not in guess:
                    match = next((item for item in items if key in item), None)
                    if match is not None:
                        guess |= {"placeholder": want, "matched": _scalar_text(match[key])}
                else:
                    match = next((i for i in items if _scalar_text(i.get(key)) == want), None)
                if match is None:
                    return "", False
                current = match
                continue
            if not _INDEX.fullmatch(inside) or not 0 <= int(inside) < len(current):
                return "", False
            current = current[int(inside)]
        else:
            return "", False
    if current is None:
        return "", False
    return (current, True) if isinstance(current, str) else (_encode(current), True)


def example_options(root: Any) -> dict:
    """What an example answer offers the sentence of the Keep tab: the lists (paths of arrays,
    '' for the answer itself) with the fields of their first item, and the objects with their
    plain fields (not an object nor a list)."""
    out: dict[str, Any] = {"lists": [], "fields": {}, "object_fields": {}}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, list):
            out["lists"].append(path)
            first = node[0] if node else None
            out["fields"][path] = list(first) if isinstance(first, dict) else []
        elif isinstance(node, dict):
            out["object_fields"][path] = [
                key for key, value in node.items() if not isinstance(value, dict | list)
            ]
            for key, value in node.items():
                walk(value, f"{path}.{key}" if path else key)

    walk(root, "")
    return out


def _datalists(options: dict) -> list[dict]:
    """The lists of the sentence, by the id suffix the editor gives its inputs: ``lists``,
    ``objects``, ``fields-<list>``, ``ofields-<object>``."""
    lists = [p for p in options["lists"] if p] + ([""] if "" in options["lists"] else [])
    out = [
        {"id": "lists", "options": lists},
        {"id": "objects", "options": [p for p in options["object_fields"] if p]},
    ]
    out += [{"id": f"fields-{p}", "options": f} for p, f in options["fields"].items()]
    out += [{"id": f"ofields-{p}", "options": f} for p, f in options["object_fields"].items()]
    return out


def try_keeps(example: str, keeps: Any) -> dict:
    """What each named kept value of a request gives on the ``example`` answer, and the lists
    the example fills: ``{error, results, lists}``. Nothing for an empty example."""
    if not str(example or "").strip():
        return {"error": "", "results": [], "lists": []}
    try:
        root = decode(example)
    except ValueError:
        return {"error": "The example is not JSON.", "results": [], "lists": []}
    results = []
    for keep in keeps if isinstance(keeps, list) else []:
        if not isinstance(keep, dict) or not keep.get("name"):
            continue
        name, path = str(keep["name"]), str(keep.get("from") or "")
        if not path.startswith("$"):
            results.append(
                {"name": name, "ok": False, "why": "Only a path of the answer ($.…) is tried here."}
            )
            continue
        guess: dict = {}
        value, found = read(root, path, guess)
        if not found:
            results.append({"name": name, "ok": False, "why": f"{path} is not in this answer."})
            continue
        results.append(
            {
                "name": name,
                "ok": True,
                "value": SECRET_MASK if keep.get("secret") else value,
                "placeholder": guess.get("placeholder", ""),
                "matched": guess.get("matched", ""),
            }
        )
    return {"error": "", "results": results, "lists": _datalists(example_options(root))}
