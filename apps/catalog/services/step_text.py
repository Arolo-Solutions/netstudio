"""The text form of a step for the steps editor.

An ``exec`` step is stored for the daemon as ``cmd``, a list of arguments, and is written in the
editor as one text, like in a terminal: several lines, ``\\`` at the end of a line to go on, quotes
for an argument with spaces. The text is cut into arguments **here, on the server** (``shlex``):
no shell is ever run, what is typed is what the container gets, a ``$`` or a ``;`` is a plain
character. The editor sends ``command`` (the text); ``normalize_steps`` turns it into ``cmd`` before
the checks and the save; ``for_editor`` gives a stored step its ``command`` text back, so a
sequence written before the editor existed shows as it is, with no migration.
"""

import copy
import mimetypes
import re
import shlex
from typing import Any

#: An argument with one of these needs quotes in the text.
_NEEDS_QUOTES = re.compile(r"[\s'\"\\]")
#: A backslash at the end of a line continues the command on the next one.
_CONTINUATION = re.compile(r"\\[ \t]*\r?\n")
#: The values the preview of a command never shows: secrets, passwords, generated, peer values.
_HIDDEN = re.compile(r"\$\{(?:secret|account:password|generated|peer)[^}]*\}")
#: What the preview shows in place of a hidden value.
DOTS = "••••••••"


def join_command(args: list[str]) -> str:
    """Write ``args`` as the text of a command: an argument is quoted only when it has a space,
    a quote or a backslash (``$``, ``{``, ``;`` and the rest stay plain: no shell reads them)."""
    parts = []
    for arg in args:
        if arg == "" or _NEEDS_QUOTES.search(arg):
            parts.append(shlex.quote(arg) if arg else "''")
        else:
            parts.append(arg)
    return " ".join(parts)


def split_command(text: str) -> list[str]:
    """Cut the text of a command into arguments; ``ValueError`` says what is wrong."""
    flat = _CONTINUATION.sub(" ", text)
    try:
        return shlex.split(flat, comments=False, posix=True)
    except ValueError as exc:
        raise ValueError(f"a quote is not closed ({exc}).") from None


#: The content type of the pack files a tool imports, by the end of the name (lower case); the
#: other names take the guess of ``mimetypes`` (its own table only, not the files of the host:
#: the same answer everywhere), else ``application/octet-stream``.
_CONTENT_TYPES = (
    (".json", "application/json"),
    (".tar.gz", "application/gzip"),
    (".tgz", "application/gzip"),
    (".gz", "application/gzip"),
    (".zip", "application/zip"),
    (".txt", "text/plain"),
    (".my", "text/plain"),
    (".mib", "text/plain"),
    (".csv", "text/plain"),
    (".yml", "text/plain"),
    (".yaml", "text/plain"),
    (".conf", "text/plain"),
    (".cfg", "text/plain"),
)

_MIMETYPES = mimetypes.MimeTypes()


def content_type_for(name: str) -> str:
    """Return the content type an API request sends a pack file ``name`` with (the editor
    shows it and stores it on the step when the file is picked)."""
    lower = (name or "").lower()
    for end, content_type in _CONTENT_TYPES:
        if lower.endswith(end):
            return content_type
    guessed, encoding = _MIMETYPES.guess_type(lower, strict=True)
    return guessed if guessed and not encoding else "application/octet-stream"


def preview_args(text: str) -> list[dict[str, str]]:
    """Return the arguments of the command ``text`` as the editor previews them: ``{text, kind}``,
    a hidden value as dots (``kind`` ``secret``), an argument with a ``${..}`` as ``var``, an
    empty one as ``''``. ``ValueError`` when the text cannot be cut (``split_command``)."""
    out = []
    for arg in split_command(text):
        shown = _HIDDEN.sub(DOTS, arg)
        kind = "secret" if shown != arg else "var" if "${" in arg else ""
        out.append({"text": shown or "''", "kind": kind})
    return out


def _walk(steps: Any, fn, path: str = "steps") -> None:
    """Call ``fn(step, path)`` for each step and each step of a loop."""
    if not isinstance(steps, list):
        return
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        here = f"{path}[{index}]"
        fn(step, here)
        _walk(step.get("steps"), fn, f"{here}.steps")


def normalize_steps(steps: Any) -> tuple[Any, list[str]]:
    """Return ``steps`` with each ``command`` text of an exec step turned into its ``cmd``
    list, and the problems (an unclosed quote, an empty command), naming the step."""
    if not isinstance(steps, list):
        return steps, []
    out = copy.deepcopy(steps)
    errors: list[str] = []

    def one(step: dict, where: str) -> None:
        if "command" not in step:
            return
        text = step.pop("command")
        if step.get("type") != "exec":
            errors.append(f"{where}: only a command step has a command text.")
            return
        if not isinstance(text, str):
            errors.append(f"{where}: the command is a text.")
            return
        try:
            args = split_command(text)
        except ValueError as exc:
            errors.append(f"{where}: {exc}")
            return
        if not args:
            errors.append(f"{where}: exec needs a command.")
        step["cmd"] = args

    _walk(out, one)
    return out, errors


def for_editor(steps: Any) -> Any:
    """Return ``steps`` with a ``command`` text on each exec step that has a ``cmd`` list."""
    if not isinstance(steps, list):
        return steps
    out = copy.deepcopy(steps)

    def one(step: dict, _where: str) -> None:
        cmd = step.get("cmd")
        if (
            step.get("type") == "exec"
            and isinstance(cmd, list)
            and all(isinstance(a, str) for a in cmd)
        ):
            step["command"] = join_command(cmd)

    _walk(out, one)
    return out
