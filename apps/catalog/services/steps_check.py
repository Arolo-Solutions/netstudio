"""The checks of a sequence of steps, shared by the stack and pack forms and the live check of the
steps editor (``POST /packs/steps-check``).

The editor keeps the steps it edits as JSON in a hidden field of the form; the form checks them
on save (``StackForm``, ``PackForm``). The editor also posts the form a moment after each change
and shows the problems of each step on its card: the same function makes both answers, so the
rules live here only. ``by_step`` sorts the lines (``steps[2].steps[0].path: ...``) by the step
they name.
"""

import json
import re
from typing import Any

from apps.catalog.services.provision_steps import StepsContext, validate_steps
from apps.catalog.services.step_text import normalize_steps

#: The step a problem names (``steps[2]`` or ``steps[2].steps[0]``) and the rest of its place.
_STEP = re.compile(r"^(steps\[\d+\](?:\.steps\[\d+\])*)(?:\.(.+))?$")


def parse(text: str) -> tuple[Any, str]:
    """Return the steps of the JSON ``text`` (an empty text is no step) and, when it is not JSON,
    what the parser says (each caller words the problem)."""
    text = (text or "").strip()
    if not text:
        return [], ""
    try:
        return json.loads(text), ""
    except json.JSONDecodeError as exc:
        return None, str(exc)


def top_count(text: str) -> int:
    """The steps of the JSON ``text``, those of the loops not counted; none when it is not a
    list (the count on the Provisioning tab of the stack page)."""
    steps, _ = parse(text)
    return len(steps) if isinstance(steps, list) else 0


def problems(
    steps: Any, context: StepsContext | None = None, *, commands_first: bool = False
) -> tuple[Any, list[str]]:
    """Return ``steps`` with the text of each command cut into its arguments, and their problems.

    ``commands_first``: a command that cannot be cut hides the other checks (the pack form).
    """
    steps, command_errors = normalize_steps(steps)
    if command_errors and commands_first:
        return steps, command_errors
    return steps, command_errors + validate_steps(steps, context)


def by_step(lines: list[str]) -> dict:
    """Sort problem lines by the step they name: ``{"steps": {path: [problem]}, "general": []}``.

    ``path`` is the place of the step (``steps[2].steps[0]``); a problem keeps the field it is
    about (``keep[0]: name is ...``). A line that names no step is general.
    """
    steps: dict[str, list[str]] = {}
    general: list[str] = []
    for line in lines:
        where, sep, message = line.partition(": ")
        match = _STEP.match(where) if sep else None
        if match is None:
            general.append(line)
            continue
        path, rest = match.group(1), match.group(2)
        steps.setdefault(path, []).append(f"{rest}: {message}" if rest else message)
    return {"steps": steps, "general": general}
