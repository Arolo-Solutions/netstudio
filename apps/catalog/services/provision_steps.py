"""Checks of a provisioning sequence (steps), the Python side of ``jobs/provision.go``.

A sequence is a list of steps, four types: ``wait``, ``exec``, ``http`` and ``foreach`` (over the
routers, no nesting). The same checks as the daemon (it refuses a bad sequence before any
step runs), plus what only NetStudio knows: the members and secrets a ``${node:..}`` or
``${secret:..}`` names, the pack files an ``${file:..}`` or an ``http`` step sends.

Variables: ``${node:..}`` (container name), ``${ip:..}`` (management address), ``${secret:..}``,
``${setting:..}`` (a setting the stack declares, set per instance),
``${peer:<instance>:<kept value>}`` (a value another instance of the lab kept: a token),
``${generated:<name>}`` (a random value made once per instance, kept, masked),
``${account:user|password|email}`` (the ``netstudio`` account of the tool), ``${instance}`` and
``${lab}`` are resolved by Django when the job is built; ``${capture:..}``, ``${router:..}``,
``${firewall:..}``, ``${file:..}``, ``${filejson:..}`` by the daemon. No condition, no script.

A template section (``templates.<slug>`` of a pack: steps run against each node of that
template) has a ``cli`` step too (commands over SSH with
the node login), and there ``${node:..}`` is a field of the node (``NODE_FIELDS``) and
``${nodejson:license_b64}`` the license as a JSON string. Any section: ``retry`` on ``http``,
``skip_if_empty``, and keeps ``regex:<re>`` and ``xpath:/a/b``. A stack section loops over the
routers or over the firewalls (``${firewall:..}``).
"""

import re
from dataclasses import dataclass, field
from typing import Any

STEP_TYPES = ("wait", "exec", "http", "foreach", "cli")
#: The types of a stack section (the steps editor of a stack offers these): ``cli`` signs in
#: to a node, so it is only in a template section.
STACK_STEP_TYPES = ("wait", "exec", "http", "foreach")
#: What a ``foreach`` loops over.
LOOPS = ("routers", "firewalls")
#: Sections of a pack: the steps of a stack, or of a node template.
STACK, TEMPLATE = "stack", "template"
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
#: Fields of a router of the lab a ``${router:..}`` reads.
ACCOUNT_FIELDS = ("user", "password", "email")
ROUTER_FIELDS = ("name", "mgmt_ip", "username", "password", "vendor", "kind", "netos")
#: Fields of a firewall of the lab a ``${firewall:..}`` reads (``token``: what its node kept).
FIREWALL_FIELDS = ("name", "mgmt_ip", "kind", "vendor", "netos", "scope", "token")
#: Fields of the node a ``${node:..}`` reads in a template section.
NODE_FIELDS = ("name", "mgmt_ip", "username", "password", "license")
#: ``${nodejson:..}`` in a template section: the value as a JSON string.
NODE_JSON_FIELDS = ("license_b64",)
#: Bounds of ``retry`` on an http step, in seconds.
RETRY_EVERY_MAX, RETRY_TIMEOUT_MAX = 300, 3600
#: ``xpath:`` keeps an absolute path of element names.
_XPATH = re.compile(r"^(/[A-Za-z_][\w.-]*)+\Z")
_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
#: ``${peer:<instance>:<kept value>}``: a value another instance of the lab kept.
_PEER = re.compile(r"^[a-z][a-z0-9-]{0,29}:[A-Za-z][A-Za-z0-9_]{0,40}\Z")
#: ``${generated:<name>}``: a random value made once per instance and kept.
_GENERATED = re.compile(r"^[a-z][a-z0-9_]{0,30}\Z")
_KEEP_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}\Z")
#: Fields each type accepts (the daemon ignores others silently: refused here, a typo is a bug).
_COMMON = {"type", "name", "keep", "skip_if_kept", "skip_if_empty", "group"}
#: Keys read only by NetStudio (display, the steps editor), never sent to the daemon
#: (``runnable``): ``group`` names a line of steps on the pack and lab pages, ``example`` is the
#: example answer of a request the Keep tab reads.
DISPLAY_KEYS = ("group", "example")
#: Longest ``group`` name, in characters.
GROUP_MAX = 60
_ALLOWED = {
    "wait": _COMMON | {"container", "timeout"},
    "exec": _COMMON | {"container", "cmd", "allow_failure"},
    "http": _COMMON
    | {
        "allow_failure",
        "method",
        "path",
        "body",
        "file",
        "field",
        "content_type",
        "auth",
        "basic",
        "accept",
        "example",
        "retry",
    },
    "foreach": _COMMON | {"each", "steps"},
    "cli": _COMMON | {"commands", "answers", "allow_failure", "timeout"},
}


@dataclass
class StepsContext:
    """What the placeholders may name: stack members and secrets, the pack files."""

    members: set[str] | None = None  # None: not checked
    secrets: set[str] | None = None
    files: set[str] | None = None
    settings: set[str] | None = None
    #: ``stack`` (the steps of a stack, or of its section in a pack) or ``template`` (the
    #: section of a node template: run against each node of it).
    section: str = STACK


@dataclass
class _Run:
    context: StepsContext
    errors: list[str] = field(default_factory=list)

    def add(self, where: str, message: str) -> None:
        """Record an error at ``where``."""
        self.errors.append(f"{where}: {message}")


def validate_steps(steps: Any, context: StepsContext | None = None) -> list[str]:
    """Return the problems of ``steps``, one line each, naming the step (empty when valid)."""
    run = _Run(context or StepsContext())
    if not isinstance(steps, list):
        return ["The steps are a list."]
    _check_list(run, steps, "steps", loop=None)
    return run.errors


def _check_list(run: _Run, steps: list, path: str, *, loop: str | None) -> None:
    for index, step in enumerate(steps):
        where = f"{path}[{index}]"
        if not isinstance(step, dict):
            run.add(where, "a step is an object.")
            continue
        kind = step.get("type")
        if kind not in STEP_TYPES:
            run.add(where, f"unknown type {kind!r} (use {', '.join(STEP_TYPES)}).")
            continue
        for key in sorted(set(step) - _ALLOWED[kind]):
            run.add(where, f"{kind} has no {key!r} setting.")
        _check_step(run, step, kind, where, loop)
        _check_keep(run, step, where)
        _check_group(run, step, where)


def _check_group(run: _Run, step: dict, where: str) -> None:
    """``group``: a short name on one line (display only, it never changes what runs)."""
    if "group" not in step:
        return
    group = step["group"]
    if (
        not isinstance(group, str)
        or not group.strip()
        or len(group.strip()) > GROUP_MAX
        or "\n" in group
        or "\r" in group
    ):
        run.add(where, f"group is a name of 1 to {GROUP_MAX} characters on one line.")


def _check_step(run: _Run, step: dict, kind: str, where: str, loop: str | None) -> None:
    if kind == "wait":
        _need_text(run, step, "container", where)
        _check_int(run, step, "timeout", where)
    elif kind == "exec":
        _need_text(run, step, "container", where)
        cmd = step.get("cmd")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
            run.add(where, "exec needs a command: a list of strings.")
        _check_allow_failure(run, step, where)
    elif kind == "http":
        _check_allow_failure(run, step, where)
        _check_http(run, step, where)
    elif kind == "cli":
        _check_cli(run, step, where)
    else:
        if loop:
            run.add(where, "a loop inside a loop is not supported.")
        if run.context.section == TEMPLATE:
            run.add(where, "foreach is only in a stack section (a template section runs per node).")
        each = step.get("each")
        if each not in LOOPS:
            run.add(where, "foreach needs each: routers or firewalls.")
        inner = step.get("steps")
        if not isinstance(inner, list) or not inner:
            run.add(where, "foreach needs steps.")
        else:
            _check_list(run, inner, f"{where}.steps", loop=each if each in LOOPS else "routers")
    skip = step.get("skip_if_empty")
    if skip is not None and not isinstance(skip, str):
        run.add(where, "skip_if_empty is a text (the step is skipped when it is empty).")
    for key, value in _texts(step):
        _check_placeholders(run, value, f"{where}.{key}", loop)


def _check_cli(run: _Run, step: dict, where: str) -> None:
    """Commands over SSH to the node, the prompts it answers: in a template section only."""
    if run.context.section != TEMPLATE:
        run.add(where, "cli is only in a template section (it signs in to a node).")
    commands = step.get("commands")
    if (
        not isinstance(commands, list)
        or not commands
        or not all(isinstance(c, str) and c.strip() for c in commands)
    ):
        run.add(where, "cli needs commands: a list of texts.")
    answers = step.get("answers")
    if answers is not None and not (
        isinstance(answers, list)
        and all(
            isinstance(a, dict)
            and set(a) == {"prompt", "send"}
            and isinstance(a["prompt"], str)
            and a["prompt"].strip()
            and isinstance(a["send"], str)
            for a in answers
        )
    ):
        run.add(where, "answers is a list of {prompt, send}: the text the node prints, the answer.")
    _check_int(run, step, "timeout", where)
    _check_allow_failure(run, step, where)


def _check_allow_failure(run: _Run, step: dict, where: str) -> None:
    """``allow_failure`` is true or false (a command or a call that fails does not stop)."""
    if "allow_failure" in step and not isinstance(step["allow_failure"], bool):
        run.add(where, "allow_failure is true or false.")


def _is_status(code: Any) -> bool:
    """True for an HTTP status: a whole number from 100 to 599."""
    return isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599


def _check_http(run: _Run, step: dict, where: str) -> None:
    path = step.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        run.add(where, "http needs a path starting with /.")
    method = step.get("method", "GET")
    if not isinstance(method, str) or method.upper() not in HTTP_METHODS:
        run.add(where, f"method is one of {', '.join(HTTP_METHODS)}.")
    accept = step.get("accept")
    if accept is not None and not isinstance(accept, list):
        run.add(where, "accept is a list of HTTP statuses.")
    elif accept:
        wrong = [str(code) for code in accept if not _is_status(code)]
        if wrong:
            verb = "is not an HTTP status" if len(wrong) == 1 else "are not HTTP statuses"
            run.add(where, f"accept: {', '.join(wrong)} {verb} (a number from 100 to 599).")
    if step.get("file") and step.get("body"):
        run.add(where, "http sends a body or a file, not both.")
    file = step.get("file")
    if file:
        files = run.context.files
        if files is not None and file not in files:
            run.add(where, f"sends the file {file!r}, which the packs do not have.")
    basic = step.get("basic")
    if basic is not None and not (
        isinstance(basic, dict)
        and isinstance(basic.get("user"), str)
        and isinstance(basic.get("password"), str)
    ):
        run.add(where, "basic is {user, password}.")
    if "retry" in step:
        _check_retry(run, step["retry"], where)


def _check_retry(run: _Run, retry: Any, where: str) -> None:
    """``{every, timeout}`` in seconds: 1 <= every <= 300, every <= timeout <= 3600."""

    def seconds(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    if not (
        isinstance(retry, dict)
        and set(retry) == {"every", "timeout"}
        and seconds(retry["every"])
        and seconds(retry["timeout"])
        and 1 <= retry["every"] <= RETRY_EVERY_MAX
        and retry["every"] <= retry["timeout"] <= RETRY_TIMEOUT_MAX
    ):
        run.add(
            where,
            f"retry is {{every, timeout}} in seconds: every from 1 to {RETRY_EVERY_MAX},"
            f" timeout from every to {RETRY_TIMEOUT_MAX}.",
        )


def _check_keep(run: _Run, step: dict, where: str) -> None:
    keeps = step.get("keep")
    if keeps is None:
        return
    if not isinstance(keeps, list):
        run.add(where, "keep is a list.")
        return
    for index, keep in enumerate(keeps):
        spot = f"{where}.keep[{index}]"
        if not isinstance(keep, dict) or not set(keep) <= {"name", "from", "secret"}:
            run.add(spot, "a keep is {name, from, secret}.")
            continue
        if not isinstance(keep.get("name"), str) or not _KEEP_NAME.match(keep["name"]):
            run.add(spot, "name is letters, digits and _, starting with a letter.")
        source = keep.get("from")
        kind = step.get("type")
        if not isinstance(source, str) or not (
            source in ("stdout", "stderr") or source.startswith(("$", "regex:", "xpath:"))
        ):
            run.add(spot, "from is stdout, stderr, a path like $.id, regex:<re> or xpath:/a/b.")
        elif source in ("stdout", "stderr") and kind != "exec":
            run.add(spot, f"{source} is only for exec steps.")
        elif source.startswith("$") and kind != "http":
            run.add(spot, "JSON paths are for http steps (an answer).")
        elif source.startswith("regex:"):
            try:
                re.compile(source[len("regex:") :])
            except re.error:
                run.add(spot, f"{source[len('regex:') :]!r} is not a regular expression.")
        elif source.startswith("xpath:") and (
            kind != "http" or not _XPATH.match(source[len("xpath:") :])
        ):
            run.add(
                spot, "xpath: is an absolute path of element names (/response/result/key), on http."
            )
    skip = step.get("skip_if_kept")
    if skip is not None and not isinstance(skip, str):
        run.add(where, "skip_if_kept is a name.")


def _need_text(run: _Run, step: dict, key: str, where: str) -> None:
    value = step.get(key)
    if not isinstance(value, str) or not value.strip():
        run.add(where, f"{step.get('type')} needs a {key}.")


def _check_int(run: _Run, step: dict, key: str, where: str) -> None:
    value = step.get(key)
    if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
        run.add(where, f"{key} is a number of seconds.")


def _texts(step: dict):
    """Yield the (field, text) pairs of a step that may hold placeholders."""
    for key in (
        "container", "path", "body", "file", "field", "content_type", "auth", "skip_if_empty",
    ):  # fmt: skip
        if isinstance(step.get(key), str):
            yield key, step[key]
    for list_key in ("cmd", "commands"):
        items = step.get(list_key)
        for index, item in enumerate(items if isinstance(items, list) else []):
            if isinstance(item, str):
                yield f"{list_key}[{index}]", item
    answers = step.get("answers")
    for index, answer in enumerate(answers if isinstance(answers, list) else []):
        if isinstance(answer, dict) and isinstance(answer.get("send"), str):
            yield f"answers[{index}].send", answer["send"]
    basic = step.get("basic")
    if isinstance(basic, dict):
        for key in ("user", "password"):
            if isinstance(basic.get(key), str):
                yield f"basic.{key}", basic[key]


def _check_placeholders(run: _Run, text: str, where: str, loop: str | None) -> None:
    context = run.context
    if context.section == TEMPLATE:
        _check_template_placeholders(text, where, run)
        return
    for name in _PLACEHOLDER.findall(text):
        kind, _, target = name.partition(":")
        if name in ("instance", "lab"):
            continue
        if kind == "account" and target in ACCOUNT_FIELDS:
            continue
        if kind == "nodejson":
            run.add(where, f"${{{name}}} is only in a template section.")
        elif kind in ("node", "ip") and target:
            if context.members is not None and target not in context.members:
                run.add(where, f"${{{name}}}: the stack has no member {target!r}.")
        elif kind == "peer":
            if not _PEER.match(target):
                run.add(where, f"${{{name}}}: use ${{peer:<instance>:<kept value>}}.")
        elif kind == "generated":
            if not _GENERATED.match(target):
                run.add(where, f"${{{name}}}: a generated value has a name like atlantic_password.")
        elif kind == "setting" and target:
            if context.settings is not None and target not in context.settings:
                run.add(where, f"${{{name}}}: the stack declares no setting {target!r}.")
        elif kind == "secret" and target:
            if context.secrets is not None and target not in context.secrets:
                run.add(where, f"${{{name}}}: the stack has no secret {target!r}.")
        elif kind in ("file", "filejson") and target:
            if context.files is not None and target not in context.files:
                run.add(where, f"${{{name}}}: the packs have no file {target!r}.")
        elif kind == "capture" and target:
            continue
        elif kind in ("router", "firewall") and target:
            _check_loop_field(run, name, kind, target, where, loop)
        else:
            run.add(where, f"unknown variable ${{{name}}}.")


def _check_loop_field(
    run: _Run, name: str, kind: str, target: str, where: str, loop: str | None
) -> None:
    """``${router:..}`` in a loop over the routers, ``${firewall:..}`` over the firewalls."""
    loop_of = {"router": "routers", "firewall": "firewalls"}[kind]
    fields = ROUTER_FIELDS if kind == "router" else FIREWALL_FIELDS
    if loop != loop_of:
        run.add(where, f"${{{name}}} is only inside a foreach over the {loop_of}.")
    elif target not in fields:
        run.add(where, f"${{{name}}}: a {kind} has {', '.join(fields)}.")


def _check_template_placeholders(text: str, where: str, run: _Run) -> None:
    """In a template section: the node fields, the lab, kept values and pack files."""
    context = run.context
    for name in _PLACEHOLDER.findall(text):
        kind, _, target = name.partition(":")
        if name == "lab" or (kind == "capture" and target):
            continue
        if kind == "node":
            if target not in NODE_FIELDS:
                run.add(where, f"${{{name}}}: a node has {', '.join(NODE_FIELDS)}.")
        elif kind == "nodejson":
            if target not in NODE_JSON_FIELDS:
                run.add(where, f"${{{name}}}: use ${{nodejson:license_b64}}.")
        elif kind in ("file", "filejson") and target:
            if context.files is not None and target not in context.files:
                run.add(where, f"${{{name}}}: the packs have no file {target!r}.")
        else:
            run.add(where, f"${{{name}}} is not available in a template section.")


def runnable(steps: Any) -> Any:
    """``steps`` without the keys only NetStudio reads (``DISPLAY_KEYS``), loops included: what
    the daemon receives. The steps keep their order; anything that is not a step is kept."""
    if not isinstance(steps, list):
        return steps
    out = []
    for step in steps:
        if isinstance(step, dict):
            step = {key: value for key, value in step.items() if key not in DISPLAY_KEYS}
            if isinstance(step.get("steps"), list):
                step["steps"] = runnable(step["steps"])
        out.append(step)
    return out


def has_http(steps) -> bool:
    """True when one of ``steps`` (or a step of a loop) calls the API of the tool: only those
    need the API address of the stack."""
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        if step.get("type") == "http" or has_http(step.get("steps")):
            return True
    return False
