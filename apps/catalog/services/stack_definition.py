"""The YAML definition of a stack.

A stack is a set of app containers dropped in a lab in one go (a Prelude Collector and its
Postgres). An administrator writes it as YAML text, close to a compose file::

    web: collector
    login: {username: admin, password: "..."}
    secrets: [db_password]
    members:
      collector:
        template: linux
        image: registry.arolo-solutions.com/prelude/prelude-collector:v1.3.0-rc.1
        env: {COLLECTOR_DB_HOST: "${node:db}", COLLECTOR_DB_PASSWORD: "${secret:db_password}"}
        volumes: {data: /app/storage}
        forwards: ["4030/tcp HTTPS"]
        wait_for: [db]
      db:
        template: linux
        image: postgres:18-alpine
        advanced: {healthcheck: {test: ["CMD-SHELL", "pg_isready"], interval: 5, retries: 10}}

``parse_definition`` is pure (no database): it checks the shape, the member keys, the
placeholders and the Advanced allow-list of a node (a stack never reaches the host
further than a node can), and returns the definition in its stored form, members in
the order of the text. The references to the catalog and the image library are checked by
``apps.catalog.services.stacks.check_definition``.

Placeholders, in env values, exec commands, entrypoint, cmd and file contents:
``${node:<member>}`` (the container name of that member in the lab), ``${secret:<name>}`` (a
secret generated per instance), ``${instance}``, ``${lab}`` and ``${peer:<instance>:<kept value>}``
(a value the provisioning of another instance of the same lab kept: a token). Any other
``${...}`` is refused. They are resolved when the ``.clab.yml`` of a start is written; a peer
value that does not exist yet (the other tool is not provisioned) is left empty there, the log of
the start says so.
"""

import posixpath
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

import yaml

from apps.catalog.models.template_env import ENV_KEY
from apps.catalog.models.template_volume import is_valid_mount_path

#: Top-level keys of a definition.
TOP_KEYS = ("web", "login", "secrets", "members")
#: Keys of a member. ``advanced`` holds the node allow-list only.
MEMBER_KEYS = (
    "template",
    "icon",
    "image",
    "env",
    "volumes",
    "forwards",
    "files",
    "wait_for",
    "advanced",
    "cpu",
    "memory_mb",
    "entrypoint",
    "cmd",
    "exec",
    "mgmt",
)
#: Icon of a member on the map and in the studio: the key of a member, the NetMap
#: icon that draws it. A member with no ``icon`` takes the icon of its template.
MEMBER_ICONS = {"server": "server", "database": "stack-database", "pc": "stack-pc"}
#: A member key: it ends the node name (``collector1-db``), so a node name part.
MEMBER_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?\Z")
#: A secret name.
SECRET_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}\Z")
#: A volume name.
VOLUME_NAME = re.compile(r"^[A-Za-z0-9-]{1,63}\Z")
#: A port forward: ``4030/tcp`` then an optional description.
FORWARD = re.compile(r"^\s*(\d{1,5})\s*/\s*(tcp|udp)\s*(.*?)\s*$", re.IGNORECASE)
#: The target of a ``${peer:<instance>:<kept value>}`` placeholder: an instance of the same lab
#: (its name) and a value its provisioning kept (a token, an id).
PEER_TARGET = re.compile(r"^[a-z][a-z0-9-]{0,29}:[A-Za-z][A-Za-z0-9_]{0,40}\Z")
#: A placeholder of a value.
PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
#: Most members, files per member, exec commands.
MAX_MEMBERS = 20
MAX_FILES = 20
MAX_EXEC = 50
MAX_TEXT = 1000
MAX_FILE_BYTES = 1024 * 1024
MAX_DESCRIPTION = 100
#: Limits of the resources, as a node (topology validation).
MAX_CPU = Decimal("999.99")
MEMORY_MB = (10, 1024 * 1024)
#: Longest definition text.
MAX_DEFINITION_BYTES = 256 * 1024


class DefinitionError(ValueError):
    """The definition cannot be read at all (not YAML, not a map)."""


@dataclass
class Checked:
    """The result of ``parse_definition``: the stored form and the problems found."""

    definition: dict | None = None
    errors: list[str] = field(default_factory=list)


def parse_definition(text: str) -> Checked:
    """Read and check the definition ``text``; ``definition`` is None when there are errors.

    The stored form: ``{"web": key or "", "login": {"username", "password"} or None,
    "secrets": [names], "members": [{"key", "template", "icon", "image", "env", "volumes",
    "forwards", "files", "wait_for", "advanced", "cpu", "memory_mb", "entrypoint", "cmd",
    "exec", "mgmt"}]}``. ``image``, ``cpu`` and ``memory_mb`` are None when the template
    default applies.
    """
    result = Checked()
    if len(text.encode()) > MAX_DEFINITION_BYTES:
        result.errors.append(f"The definition is larger than {MAX_DEFINITION_BYTES // 1024} kB.")
        return result
    try:
        data = _load(text)
    except DefinitionError as exc:
        result.errors.append(str(exc))
        return result
    return parse_data(data)


def parse_data(data: dict) -> Checked:
    """Check the definition ``data`` (the YAML shape: what ``parse_definition`` reads from text).

    The stack form builds this shape from its fields; the result is the stored form.
    """
    result = Checked()
    errors = result.errors
    for key in data:
        if key not in TOP_KEYS:
            errors.append(f"{key}: not a stack key (keys: {', '.join(TOP_KEYS)}).")
    secrets = _secrets(data.get("secrets"), errors)
    raw_members = data.get("members")
    if not isinstance(raw_members, dict) or not raw_members:
        errors.append("members: expected a map of members (name: settings), at least one.")
        return result
    if len(raw_members) > MAX_MEMBERS:
        errors.append(f"members: at most {MAX_MEMBERS} members.")
    keys = [str(key) for key in raw_members]
    for key in keys:
        if not MEMBER_NAME.match(key):
            errors.append(
                f"members: {key!r} is not a valid member name (lower case letters, digits and -,"
                " at most 30)."
            )
    members = [_member(str(key), spec, keys, secrets, errors) for key, spec in raw_members.items()]
    web = data.get("web") or ""
    if not isinstance(web, str):
        errors.append("web: expected the name of a member.")
        web = ""
    elif web and web not in keys:
        errors.append(f"web: {web} is not a member.")
    elif web and not next(m for m in members if m["key"] == web)["forwards"]:
        errors.append(f"web: {web} has no port forward, the address of the tool.")
    login = _login(data.get("login"), errors)
    _check_wait_for(members, errors)
    if not errors:
        result.definition = {"web": web, "login": login, "secrets": secrets, "members": members}
    return result


def placeholders(value: str) -> list[str]:
    """Return the placeholders of ``value``, without ``${`` and ``}``."""
    return PLACEHOLDER.findall(value)


def placeholder_problem(name: str, members: list[str], secrets: list[str]) -> str:
    """Return why the placeholder ``${name}`` is refused, or ""."""
    if name in ("instance", "lab"):
        return ""
    kind, _, target = name.partition(":")
    if kind == "node":
        return "" if target in members else f"${{{name}}}: {target or '(none)'} is not a member."
    if kind == "secret":
        return "" if target in secrets else f"${{{name}}}: {target or '(none)'} is not a secret."
    if kind == "peer":
        if PEER_TARGET.match(target):
            return ""
        return (
            f"${{{name}}}: use ${{peer:<instance>:<kept value>}},"
            " for example ${peer:maestro1:token}."
        )
    return (
        f"${{{name}}} is not a placeholder (${{node:<member>}}, ${{secret:<name>}}, ${{instance}},"
        " ${lab}, ${peer:<instance>:<kept value>})."
    )


def file_name(path: str) -> str:
    """Return the name of a member file: the last part of its path in the container."""
    return posixpath.basename(path.rstrip("/"))


def _load(text: str) -> dict:
    """Return the YAML map of ``text`` or raise ``DefinitionError``."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise DefinitionError(f"Not valid YAML: {getattr(exc, 'problem', None) or exc}.") from None
    if not isinstance(data, dict):
        raise DefinitionError("Expected a YAML map with web, login, secrets and members.")
    return data


def _secrets(value: Any, errors: list[str]) -> list[str]:
    """Return the secret names of ``secrets:``."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        errors.append("secrets: expected a list of names.")
        return []
    for name in value:
        if not SECRET_NAME.match(name):
            errors.append(f"secrets: {name!r} is not a valid name (lower case, digits and _).")
    if len(set(value)) != len(value):
        errors.append("secrets: a name is listed twice.")
    return list(dict.fromkeys(value))


def _login(value: Any, errors: list[str]) -> dict | None:
    """Return ``login:`` as ``{"username", "password"}``, or None."""
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or set(value) - {"username", "password"}
        or not isinstance(value.get("username"), str)
        or not value["username"].strip()
        or not isinstance(value.get("password", ""), str | int)
    ):
        errors.append("login: expected {username: ..., password: ...}.")
        return None
    return {"username": value["username"].strip(), "password": str(value.get("password", ""))}


def _member(key: str, spec: Any, keys: list[str], secrets: list[str], errors: list[str]) -> dict:
    """Return member ``key`` in its stored form; its problems go to ``errors``."""
    where = f"members.{key}"
    member: dict[str, Any] = {
        "key": key,
        "template": "",
        "icon": "",
        "image": None,
        "env": {},
        "volumes": [],
        "forwards": [],
        "files": [],
        "wait_for": [],
        "advanced": {},
        "cpu": None,
        "memory_mb": None,
        "entrypoint": "",
        "cmd": "",
        "exec": [],
        "mgmt": True,
    }
    if not isinstance(spec, dict):
        errors.append(f"{where}: expected a map of settings.")
        return member
    for name in spec:
        if name not in MEMBER_KEYS:
            errors.append(
                f"{where}.{name}: not a member key (keys: {', '.join(MEMBER_KEYS)}); containerlab"
                " keys go in advanced."
            )
    texts: list[tuple[str, str]] = []
    template = spec.get("template")
    if not isinstance(template, str) or not template.strip():
        errors.append(f"{where}.template: enter the slug of an app template (linux).")
    else:
        member["template"] = template.strip()
    icon = spec.get("icon")
    if icon is not None:
        if icon in MEMBER_ICONS:
            member["icon"] = icon
        else:
            errors.append(f"{where}.icon: expected one of {', '.join(MEMBER_ICONS)}.")
    image = spec.get("image")
    if image is not None:
        if not isinstance(image, str) or not image.strip() or len(image) > 400:
            errors.append(f"{where}.image: expected an image reference (repository:tag).")
        else:
            member["image"] = image.strip()
    member["env"] = _env(spec.get("env"), where, errors, texts)
    member["volumes"] = _volumes(spec.get("volumes"), where, errors)
    member["forwards"] = _forwards(spec.get("forwards"), where, errors)
    member["files"] = _files(spec.get("files"), where, errors, texts)
    member["wait_for"] = _wait_for(spec.get("wait_for"), key, keys, where, errors)
    member["advanced"] = _advanced(spec.get("advanced"), where, errors)
    member["cpu"] = _cpu(spec.get("cpu"), where, errors)
    member["memory_mb"] = _memory(spec.get("memory_mb"), where, errors)
    for name in ("entrypoint", "cmd"):
        value = spec.get(name)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > MAX_TEXT:
            errors.append(f"{where}.{name}: expected a command (shell form, one line).")
            continue
        member[name] = value.strip()
        texts.append((f"{where}.{name}", value))
    member["exec"] = _exec(spec.get("exec"), where, errors, texts)
    mgmt = spec.get("mgmt", True)
    if not isinstance(mgmt, bool):
        errors.append(f"{where}.mgmt: expected true or false.")
    else:
        member["mgmt"] = mgmt
        if not mgmt and member["forwards"]:
            errors.append(f"{where}: a member off the management network has no port forward.")
    for place, text in texts:
        for name in placeholders(text):
            if problem := placeholder_problem(name, keys, secrets):
                errors.append(f"{place}: {problem}")
    return member


def _env(value: Any, where: str, errors: list[str], texts: list) -> dict[str, str]:
    """Return ``env:`` as names to strings."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append(f"{where}.env: expected a map of names to values.")
        return {}
    env = {}
    for name, item in value.items():
        if not isinstance(name, str) or not ENV_KEY.match(name):
            errors.append(f"{where}.env: {name!r} is not a variable name.")
            continue
        if isinstance(item, dict | list) or item is None:
            errors.append(f"{where}.env.{name}: expected a single value.")
            continue
        text = str(item).lower() if isinstance(item, bool) else str(item)
        env[name] = text
        texts.append((f"{where}.env.{name}", text))
    return env


def _volumes(value: Any, where: str, errors: list[str]) -> list[dict[str, str]]:
    """Return ``volumes:`` (``{name: path}``) as ``[{"name", "path"}]``."""
    if value is None:
        return []
    if not isinstance(value, dict):
        errors.append(f"{where}.volumes: expected a map of volume names to mount paths.")
        return []
    volumes = []
    paths = set()
    for name, path in value.items():
        if not isinstance(name, str) or not VOLUME_NAME.match(name):
            errors.append(f"{where}.volumes: {name!r} is not a volume name (letters, digits, -).")
            continue
        if not isinstance(path, str) or not is_valid_mount_path(path):
            errors.append(f"{where}.volumes.{name}: expected an absolute mount path (/var/lib/x).")
            continue
        if path in paths:
            errors.append(f"{where}.volumes.{name}: {path} is mounted twice.")
            continue
        paths.add(path)
        volumes.append({"name": name, "path": path})
    return volumes


def _forwards(value: Any, where: str, errors: list[str]) -> list[dict]:
    """Return ``forwards:`` (``["4030/tcp HTTPS"]``) as ``[{port, protocol, description}]``."""
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(f'{where}.forwards: expected a list such as ["4030/tcp HTTPS"].')
        return []
    forwards = []
    seen = set()
    for item in value:
        match = FORWARD.match(str(item)) if isinstance(item, str | int) else None
        if match is None:
            errors.append(f"{where}.forwards: {item!r} is not port/protocol (4030/tcp HTTPS).")
            continue
        port, protocol, description = int(match[1]), match[2].lower(), match[3]
        if not 1 <= port <= 65535:
            errors.append(f"{where}.forwards: {port} is not a port (1 to 65535).")
            continue
        if (port, protocol) in seen:
            errors.append(f"{where}.forwards: {port}/{protocol} is listed twice.")
            continue
        if len(description) > MAX_DESCRIPTION:
            errors.append(f"{where}.forwards: a description has at most {MAX_DESCRIPTION} chars.")
            continue
        seen.add((port, protocol))
        forwards.append({"port": port, "protocol": protocol, "description": description})
    return forwards


def _files(value: Any, where: str, errors: list[str], texts: list) -> list[dict[str, str]]:
    """Return ``files:`` (``{path: content}``) as ``[{"name", "path", "content"}]``."""
    from apps.labs.services.node_options import file_name_problem

    if value is None:
        return []
    if not isinstance(value, dict):
        errors.append(f"{where}.files: expected a map of paths in the container to contents.")
        return []
    if len(value) > MAX_FILES:
        errors.append(f"{where}.files: at most {MAX_FILES} files.")
    files = []
    names = set()
    for path, content in value.items():
        if not isinstance(path, str) or not path.startswith("/") or path.endswith("/"):
            errors.append(f"{where}.files: {path!r} is not an absolute file path.")
            continue
        name = file_name(path)
        if problem := file_name_problem(name):
            errors.append(f"{where}.files.{path}: the file name {name!r}: {problem}.")
            continue
        if name in names:
            errors.append(f"{where}.files.{path}: two files are named {name}.")
            continue
        if not isinstance(content, str) or len(content.encode()) > MAX_FILE_BYTES:
            errors.append(f"{where}.files.{path}: expected a text of at most 1 MB.")
            continue
        names.add(name)
        files.append({"name": name, "path": path, "content": content})
        texts.append((f"{where}.files.{path}", content))
    return files


def _wait_for(value: Any, key: str, keys: list[str], where: str, errors: list[str]) -> list[str]:
    """Return ``wait_for:``, the members this one waits for."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        errors.append(f"{where}.wait_for: expected a list of members.")
        return []
    for item in value:
        if item == key:
            errors.append(f"{where}.wait_for: a member cannot wait for itself.")
        elif item not in keys:
            errors.append(f"{where}.wait_for: {item} is not a member.")
    return list(dict.fromkeys(value))


def _advanced(value: Any, where: str, errors: list[str]) -> dict:
    """Return ``advanced:``, checked against the node allow-list."""
    from apps.labs.services.node_options import advanced_problems, normalize_advanced

    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append(f"{where}.advanced: expected a map of containerlab keys.")
        return {}
    value = normalize_advanced(value)
    for problem in advanced_problems(value):
        errors.append(f"{where}.advanced: {problem}")
    return value


def _cpu(value: Any, where: str, errors: list[str]) -> str | None:
    """Return ``cpu:`` as a decimal string, or None for the template default."""
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = Decimal(0)
    if isinstance(value, bool) or not number.is_finite() or not 0 < number <= MAX_CPU:
        errors.append(f"{where}.cpu: expected a number of vCPU from 0.01 to 999.99.")
        return None
    return format(number.quantize(Decimal("0.01")).normalize(), "f")


def _memory(value: Any, where: str, errors: list[str]) -> int | None:
    """Return ``memory_mb:``, or None for the template default."""
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not (MEMORY_MB[0] <= value <= MEMORY_MB[1])
    ):
        errors.append(f"{where}.memory_mb: expected a whole number of MB from 10 to 1048576.")
        return None
    return value


def _exec(value: Any, where: str, errors: list[str], texts: list) -> list[str]:
    """Return ``exec:``, the commands containerlab runs once the member is up."""
    if value is None:
        return []
    if (
        not isinstance(value, list)
        or len(value) > MAX_EXEC
        or not all(isinstance(item, str) and item.strip() and "\n" not in item for item in value)
        or any(len(item) > MAX_TEXT for item in value)
    ):
        errors.append(f"{where}.exec: expected a list of one-line commands.")
        return []
    for index, item in enumerate(value):
        texts.append((f"{where}.exec[{index}]", item))
    return [item.strip() for item in value]


def _check_wait_for(members: list[dict], errors: list[str]) -> None:
    """A member waited for needs a healthcheck (``wait-for`` waits for ``healthy``), and
    no member waits for itself through others (a cycle would never start)."""
    waits = {member["key"]: set(member["wait_for"]) for member in members}
    for start in waits:
        seen, todo = set(), list(waits[start] - {start})
        while todo:
            key = todo.pop()
            if key == start:
                errors.append(f"members.{start}.wait_for: it waits for itself through others.")
                break
            if key not in seen:
                seen.add(key)
                todo += waits.get(key, ())
    healthy = {member["key"] for member in members if member["advanced"].get("healthcheck")}
    keys = {member["key"] for member in members}
    for member in members:
        for target in member["wait_for"]:
            if target != member["key"] and target in keys and target not in healthy:
                errors.append(
                    f"members.{member['key']}.wait_for: {target} has no healthcheck"
                    " (advanced.healthcheck): nothing would say it is ready."
                )


def definition_data(
    stack_web: str, login: dict | None, secrets: list[str], members: list[dict]
) -> dict:
    """Return the YAML shape of a stored definition (the inverse of ``parse_data``).

    Empty and default settings are left out, so the text that ``dump_definition`` writes is the
    one an administrator would have typed.
    """
    data: dict[str, Any] = {}
    if stack_web:
        data["web"] = stack_web
    if login:
        data["login"] = {"username": login["username"], "password": login.get("password", "")}
    if secrets:
        data["secrets"] = list(secrets)
    data["members"] = {member["key"]: _member_data(member) for member in members}
    return data


def _member_data(member: dict) -> dict:
    """Return one stored member in the YAML shape, in the key order of ``MEMBER_KEYS``."""
    spec: dict[str, Any] = {"template": member["template"]}
    if member.get("icon"):
        spec["icon"] = member["icon"]
    if member.get("image"):
        spec["image"] = member["image"]
    if member.get("env"):
        spec["env"] = dict(member["env"])
    if member.get("volumes"):
        spec["volumes"] = {v["name"]: v["path"] for v in member["volumes"]}
    if member.get("forwards"):
        spec["forwards"] = [
            f"{f['port']}/{f['protocol']} {f['description']}".strip() for f in member["forwards"]
        ]
    if member.get("files"):
        spec["files"] = {f["path"]: f["content"] for f in member["files"]}
    if member.get("wait_for"):
        spec["wait_for"] = list(member["wait_for"])
    if member.get("advanced"):
        spec["advanced"] = member["advanced"]
    if member.get("cpu"):
        spec["cpu"] = float(member["cpu"]) if "." in str(member["cpu"]) else int(member["cpu"])
    if member.get("memory_mb"):
        spec["memory_mb"] = member["memory_mb"]
    for name in ("entrypoint", "cmd"):
        if member.get(name):
            spec[name] = member[name]
    if member.get("exec"):
        spec["exec"] = list(member["exec"])
    if member.get("mgmt") is False:
        spec["mgmt"] = False
    return spec


def dump_definition(data: dict) -> str:
    """Return the YAML text of ``data``, keys in order, for the read-only view and the export."""
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
