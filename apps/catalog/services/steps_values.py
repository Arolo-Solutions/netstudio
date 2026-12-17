"""What the steps editor offers, sent by the server: the step types, the HTTP methods and
the values a step can insert (the "${ } Insert a value" menu), from the constants of
``provision_steps`` and what the form holds (members, secrets, settings, pack files).

The pages give it to the editor in a ``json_script`` (``steps-catalog``); the live check
(``POST /packs/steps-check``) sends the values again after each change, so a member or a setting
typed in the form shows in the menu. The editor adds the values kept by the steps before the one
being edited (``kept`` group) and the fields of a router inside a loop only (``loop`` group).

The side panel "Values for the steps" of the stack page (``panel_groups``) is rendered by the
server too, again after each change of the form (``POST /packs/steps-values``).
"""

import json
from typing import Any

from apps.catalog.services import steps_readonly
from apps.catalog.services.provision_steps import (
    ACCOUNT_FIELDS,
    HTTP_METHODS,
    ROUTER_FIELDS,
    STACK_STEP_TYPES,
)

#: The words of the "Add a step" buttons.
TYPE_LABELS = {
    "wait": "Wait",
    "exec": "Command",
    "http": "API request",
    "foreach": "For each router",
}
#: What the menu says of each value of the account of the tool.
_ACCOUNT_NOTES = {"user": "netstudio", "password": "secret", "email": ""}


def catalog(
    members: list[str],
    secrets: list[str],
    settings: list[str],
    files: list[tuple[str, str]] | None = None,
) -> dict:
    """Return the data of the editor: the step types (all, and those a loop may hold), the
    methods, the member keys, the groups of values (``value_groups``) and the line a step just
    added shows until the live check answers for it (``pending``, by type)."""
    types = [{"type": t, "label": TYPE_LABELS[t]} for t in STACK_STEP_TYPES]
    pending = steps_readonly.step_lines([{"type": t} for t in STACK_STEP_TYPES])
    return {
        "types": types,
        "inner_types": [t for t in types if t["type"] != "foreach"],
        "methods": list(HTTP_METHODS),
        "members": list(members),
        "values": value_groups(members, secrets, settings, files or []),
        "pending": {t: pending[f"steps[{i}]"] for i, t in enumerate(STACK_STEP_TYPES)},
    }


def value_groups(
    members: list[str], secrets: list[str], settings: list[str], files: list[tuple[str, str]]
) -> list[dict]:
    """Return the groups of the "Insert a value" menu: ``{name, items: [[value, note]]}``, with
    ``kept: true`` on the group the editor fills with the values kept before the step and
    ``loop: true`` on the one shown inside a loop only. ``files`` is ``(pack, file)`` pairs."""
    shown = members or ["app"]  # an example when the form has no member (a pack)
    groups = [
        {
            "name": "Members",
            "items": [[f"${{node:{m}}}", "container"] for m in shown]
            + [[f"${{ip:{m}}}", "mgmt address"] for m in shown],
        },
        {
            "name": "Account",
            "items": [[f"${{account:{f}}}", _ACCOUNT_NOTES.get(f, "")] for f in ACCOUNT_FIELDS],
        },
        {
            "name": "Secrets",
            "items": [[f"${{secret:{s}}}", "secret"] for s in secrets]
            or [["${secret:}", "name of a secret"]],
        },
        {
            "name": "Settings",
            "items": [[f"${{setting:{s}}}", "per instance"] for s in settings]
            or [["${setting:}", "name of a setting"]],
        },
        {"name": "Lab", "items": [["${instance}", "instance name"], ["${lab}", "lab name"]]},
        {"name": "Kept before this step", "kept": True, "items": [["${capture:}", "none yet"]]},
        {
            "name": "Router of the loop",
            "loop": True,
            "items": [[f"${{router:{f}}}", ""] for f in ROUTER_FIELDS],
        },
    ]
    pack_files = []
    for pack, name in files:
        pack_files.append([f"${{file:{name}}}", pack])
        if name.lower().endswith(".json"):
            pack_files.append([f"${{filejson:{name}}}", pack])
    if pack_files:
        groups.append({"name": "Files of the packs", "items": pack_files})
    groups.append(
        {
            "name": "Other",
            "items": [
                ["${generated:}", "made once per instance"],
                ["${peer:instance:value}", "another instance"],
            ],
        }
    )
    return groups


def kept_names(steps: Any) -> list[dict]:
    """The values a sequence keeps, in order: ``{name, at, secret}``, ``at`` the number of the step
    that keeps it ("3", "4.2")."""
    out: list[dict] = []

    def walk(items: Any, prefix: str) -> None:
        for index, step in enumerate(items if isinstance(items, list) else [], start=1):
            if not isinstance(step, dict):
                continue
            at = f"{prefix}{index}"
            for keep in step.get("keep") or []:
                if isinstance(keep, dict) and keep.get("name"):
                    out.append({"name": keep["name"], "at": at, "secret": bool(keep.get("secret"))})
            walk(step.get("steps"), f"{at}.")

    walk(steps, "")
    return out


def kept_before(steps: Any) -> dict[str, list[list[str]]]:
    """The values kept before each step, by its place (``steps[2].steps[0]``): the items of the
    "Kept before this step" group of its "Insert a value" menu, ``[value, "step 3"]``."""
    out: dict[str, list[list[str]]] = {}
    seen: list[list[str]] = []

    def walk(items: Any, number: str, place: str) -> None:
        for index, step in enumerate(items if isinstance(items, list) else []):
            if not isinstance(step, dict):
                continue
            at, path = f"{number}{index + 1}", f"{place}[{index}]"
            out[path] = list(seen)
            for keep in step.get("keep") or []:
                if isinstance(keep, dict) and keep.get("name"):
                    seen.append([f"${{capture:{keep['name']}}}", f"step {at}"])
            walk(step.get("steps"), f"{at}.", f"{path}.steps")

    walk(steps, "", "steps")
    return out


def kept_options(steps: Any) -> list[list[str]]:
    """The names "Skip if this value is already kept" offers: ``[name, "kept by step 3"]``,
    once each, with the first step that keeps it."""
    first: dict[str, str] = {}
    for kept in kept_names(steps):
        first.setdefault(kept["name"], kept["at"])
    return [[name, f"kept by step {at}"] for name, at in first.items()]


def editor_state(steps: Any) -> dict:
    """What the steps editor draws from the steps it holds, written here once: the collapsed
    line of each step (``lines``), the runs it folds (``folds``), the count of its toolbar
    (``count_text``), the values kept before each step (``kept_before``) and the names a step
    can skip on (``kept``). The page gives it for the stored steps, the live check for the
    steps as they are edited."""
    return {
        "lines": steps_readonly.step_lines(steps),
        "folds": steps_readonly.folds(steps),
        "count_text": steps_readonly.count_text(steps),
        "kept_before": kept_before(steps),
        "kept": kept_options(steps),
    }


def editor_state_of_text(text: Any) -> dict:
    """``editor_state`` of the steps JSON a page gives the editor; empty when it is not JSON."""
    try:
        steps = json.loads(text) if text else []
    except TypeError, ValueError:
        steps = []
    return editor_state(steps)


def panel_groups(members: list[str], secrets: list[str], settings: list[str], steps: Any) -> dict:
    """The side panel of the stack page: what NetStudio fills at start, what the daemon fills
    while running, what the sequence keeps. Each item is ``{value, note, kind}`` (``kind`` colours
    the note: ``secret``, ``keep`` or empty)."""

    def item(value: str, note: str, kind: str = "") -> dict:
        return {"value": value, "note": note, "kind": kind}

    start = (
        [item(f"${{node:{m}}}", "container") for m in members]
        + [item(f"${{ip:{m}}}", "mgmt address") for m in members]
        + [item(f"${{secret:{s}}}", "secret") for s in secrets]
        + [item(f"${{setting:{s}}}", "setting") for s in settings]
        + [
            item("${account:user}", "netstudio"),
            item("${account:password}", "hidden"),
            item("${account:email}", ""),
            item("${instance}", "instance"),
            item("${lab}", "lab"),
        ]
    )
    running = [
        item("${router:name}", "in a loop"),
        item("${router:mgmt_ip}", "in a loop"),
        item("${file:name}", "pack file"),
        item("${filejson:name}", "pack file"),
    ]
    kept = [
        item(f"${{capture:{k['name']}}}", f"step {k['at']}", "secret" if k["secret"] else "keep")
        for k in kept_names(steps)
    ]
    return {
        "groups": [
            {"name": "Filled by NetStudio at start", "items": start},
            {"name": "Filled by the daemon while running", "items": running},
            {"name": "Kept by this sequence", "items": kept},
        ],
        "kept": bool(kept),
    }
