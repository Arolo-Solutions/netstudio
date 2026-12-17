"""containerlab node parameters beyond the basics (the Advanced section of the studio).

What a node can carry on top of image, resources, environment and exec commands, how it is
checked and how it is rendered in the generated ``.clab.yml``:

- ``type`` and ``credentials``: template default, node override (empty: the default).
- ``license``: the template license file, or the node override; written in the lab folder by
  the start only (``licenses/<node>.lic``), never in the Export zip nor in a log.
- ``entrypoint``, ``cmd``, ``startup-delay``, ``stages`` (``wait-for`` only),
  ``enforce-startup-config`` (also set when a saved version is chosen),
  ``suppress-startup-config``.
- Node files (``NodeFile``): written in the lab folder and bound into the container.
- ``advanced``: a map of the keys of ``ADVANCED_KEYS``, each checked for its type, rendered as
  it is. Keys that give access to the host (``REFUSED_KEYS``) are never accepted.
"""

import base64
import ipaddress
import re
from collections.abc import Callable, Iterable
from typing import Any

import yaml

from apps.labs.models import Node, NodeFile
from apps.labs.models.node_file import MAX_NODE_FILES

#: Folder of the license files a start writes, relative to the topology file.
LICENSE_FOLDER = "licenses"
#: Longest license file.
MAX_LICENSE_BYTES = 1024 * 1024
#: Stages of a containerlab node, in order (``stages:``).
STAGES = ("create", "create-links", "configure", "healthy", "exit")
#: Longest values of the plain fields.
MAX_TYPE = 100
MAX_USERNAME = 100
MAX_PASSWORD = 200
MAX_COMMAND = 1000
#: Longest startup delay, in seconds (an hour).
MAX_STARTUP_DELAY = 3600
#: Most ``wait-for`` entries of a node.
MAX_WAIT_FOR = 50
#: Largest ``advanced`` map, once written as JSON.
MAX_ADVANCED_BYTES = 16 * 1024
#: Name of a node file: no folder, no leading dot-dot.
FILE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}\Z")
#: Restart policies of Docker (containerlab ``restart-policy``).
RESTART_POLICIES = ("no", "on-failure", "always", "unless-stopped")
_SIZE = re.compile(r"^\s*\d+(?:\.\d+)?\s*(?:[kmg]i?b?|b)?\s*$", re.IGNORECASE)
_CAPABILITY = re.compile(r"^[A-Z][A-Z0-9_]*\Z")
_LABEL_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
_SYSCTL_KEY = re.compile(r"^[a-z0-9_]+(?:[./][A-Za-z0-9_-]+)+\Z")
#: Start of the Docker labels NetStudio sets itself: ``netstudio.lab`` on the lab containers,
#: the lab bridge and the volumes, ``netstudio.volume`` on the volumes, ``netstudio.probe`` on
#: the probe containers. The daemon trusts them (a destroy leaves the containers of another
#: lab), so a node never sets one.
RESERVED_LABEL_PREFIX = "netstudio."

#: containerlab keys that reach the host: never accepted. ``cgroup*`` keys too.
REFUSED_KEYS = frozenset(
    {"binds", "env-files", "runtime", "privileged", "pid-mode", "security-opts"}
)
#: Keys NetStudio sets through their own fields: not accepted in ``advanced``.
OWN_FIELD_KEYS = frozenset(
    {
        "kind",
        "image",
        "type",
        "license",
        "credentials",
        "entrypoint",
        "cmd",
        "startup-delay",
        "stages",
        "wait-for",
        "enforce-startup-config",
        "suppress-startup-config",
        "startup-config",
        "mgmt-ipv4",
        "network-mode",
        "cpu",
        "memory",
        "env",
        "exec",
        "ports",
        "volumes",
    }
)


def is_refused_key(key: str) -> bool:
    """True for a key that gives access to the host (``REFUSED_KEYS`` and ``cgroup*``)."""
    return key in REFUSED_KEYS or key.startswith("cgroup")


def is_reserved_label(key: Any) -> bool:
    """True for a Docker label name NetStudio sets itself (``RESERVED_LABEL_PREFIX``)."""
    return isinstance(key, str) and key.lower().startswith(RESERVED_LABEL_PREFIX)


def reserved_labels_problem(labels: Any) -> str:
    """Return why the ``labels`` map is refused for its reserved names, or ""."""
    if not isinstance(labels, dict):
        return ""
    reserved = sorted(key for key in labels if is_reserved_label(key))
    if not reserved:
        return ""
    return (
        f"labels: {', '.join(reserved)} cannot be set, NetStudio sets the labels that start"
        f" with {RESERVED_LABEL_PREFIX} itself."
    )


# Checks of the advanced map: each returns why the value is refused, or "".


def _string(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_COMMAND:
        return "a non-empty text"
    return ""


def _string_list(item_problem: Callable[[str], bool] = lambda _item: False) -> Callable:
    def check(value: Any) -> str:
        if not isinstance(value, list) or not value or len(value) > 50:
            return "a list of 1 to 50 texts"
        for item in value:
            if not isinstance(item, str) or not item.strip() or item_problem(item):
                return "a list of 1 to 50 texts"
        return ""

    return check


def _scalar_map(key_pattern: re.Pattern) -> Callable:
    def check(value: Any) -> str:
        if not isinstance(value, dict) or not value or len(value) > 100:
            return "a map of 1 to 100 names to values"
        for key, item in value.items():
            if not isinstance(key, str) or not key_pattern.match(key):
                return f"a map of names to values ({key!r} is not a valid name)"
            if isinstance(item, dict | list) or item is None:
                return f"a map of names to values ({key} has no single value)"
        return ""

    return check


def _size(value: Any) -> str:
    if isinstance(value, bool) or not (
        isinstance(value, int) and value > 0 or isinstance(value, str) and _SIZE.match(value)
    ):
        return "a size such as 256MB or 1GB"
    return ""


def _devices(value: Any) -> str:
    problem = _string_list(lambda item: not item.startswith("/dev/") or ".." in item)(value)
    return "a list of device paths under /dev/" if problem else ""


def _capabilities(value: Any) -> str:
    problem = _string_list(lambda item: not _CAPABILITY.match(item))(value)
    return "a list of capabilities such as NET_ADMIN" if problem else ""


def _restart_policy(value: Any) -> str:
    return "" if value in RESTART_POLICIES else f"one of {', '.join(RESTART_POLICIES)}"


def _dns(value: Any) -> str:
    if not isinstance(value, dict) or not value or set(value) - {"servers", "search", "options"}:
        return "a map with servers, search and options (lists)"
    for key, item in value.items():
        if _string_list()(item):
            return f"a map with servers, search and options ({key} must be a list of texts)"
    for server in value.get("servers", []):
        try:
            ipaddress.ip_address(server)
        except ValueError:
            return f"a map with servers, search and options ({server} is not an address)"
    return ""


def _healthcheck(value: Any) -> str:
    allowed = {"test", "start-period", "interval", "timeout", "retries"}
    if not isinstance(value, dict) or "test" not in value or set(value) - allowed:
        return "a map with test (a list) and start-period, interval, timeout, retries"
    test = value["test"]
    if _string_list()(test) or test[0] not in ("CMD", "CMD-SHELL", "NONE"):
        return "a map whose test is a list starting with CMD or CMD-SHELL"
    for key in allowed - {"test"}:
        if key in value and (
            isinstance(value[key], bool) or not isinstance(value[key], int) or value[key] < 0
        ):
            return f"a map whose {key} is a whole number of seconds (retries: a count)"
    return ""


def _ipv6(value: Any) -> str:
    try:
        ipaddress.IPv6Address(str(value))
    except ValueError:
        return "an IPv6 address"
    return ""


#: Keys of the advanced map and the check of their value.
ADVANCED_KEYS: dict[str, Callable[[Any], str]] = {
    "user": _string,
    "labels": _scalar_map(_LABEL_KEY),
    "sysctls": _scalar_map(_SYSCTL_KEY),
    "devices": _devices,
    "cap-add": _capabilities,
    "shm-size": _size,
    "dns": _dns,
    "restart-policy": _restart_policy,
    "healthcheck": _healthcheck,
    "aliases": _string_list(),
    "mgmt-ipv6": _ipv6,
}
#: Keys whose map is merged from defaults, kind and node at the import (containerlab).
MERGED_KEYS = ("labels", "sysctls")


def normalize_advanced(value: dict) -> dict:
    """Return ``value`` with the YAML spellings containerlab means: ``restart-policy: no``."""
    out = dict(value)
    if out.get("restart-policy") is False:
        out["restart-policy"] = "no"
    return out


def advanced_problems(value: dict) -> list[str]:
    """Return why each key of the advanced map ``value`` is refused (empty: accepted)."""
    problems = []
    for key in sorted(value, key=str):
        name = str(key)
        if is_refused_key(name):
            problems.append(f"{name}: not supported, it gives access to the host.")
        elif name in OWN_FIELD_KEYS:
            problems.append(f"{name}: set it in its own field, not in the advanced map.")
        elif name not in ADVANCED_KEYS:
            allowed = ", ".join(ADVANCED_KEYS)
            problems.append(f"{name}: not a supported key (supported: {allowed}).")
        elif name == "labels" and (reserved := reserved_labels_problem(value[key])):
            problems.append(reserved)
        elif problem := ADVANCED_KEYS[name](value[key]):
            problems.append(f"{name}: expected {problem}.")
    try:
        size = len(yaml.safe_dump(value).encode())
    except yaml.YAMLError:
        size = 0
    if size > MAX_ADVANCED_BYTES:
        problems.append(f"The advanced map is larger than {MAX_ADVANCED_BYTES // 1024} kB.")
    return problems


def parse_advanced_text(text: str) -> tuple[dict | None, str]:
    """Read the advanced field typed in the studio (YAML or JSON): the map, or None and why."""
    if not text.strip():
        return {}, ""
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return None, f"Advanced: not valid YAML or JSON ({getattr(exc, 'problem', exc)})."
    if value is None:
        return {}, ""
    if not isinstance(value, dict):
        return None, "Advanced: expected a map of containerlab keys (key: value)."
    return normalize_advanced(value), ""


def stages_problems(stages: Any, own_name: str, node_names: Iterable[str]) -> list[str]:
    """Return why ``stages`` is refused: ``{stage: {"wait-for": [{node, stage}]}}`` only.

    Each ``node`` is another node of the lab; stage names are containerlab's (``STAGES``).
    """
    if not isinstance(stages, dict):
        return ["Wait for: expected a map of stages."]
    names = set(node_names)
    problems = []
    count = 0
    for stage, spec in stages.items():
        if stage not in STAGES:
            problems.append(f"Wait for: {stage} is not a stage ({', '.join(STAGES)}).")
            continue
        if not isinstance(spec, dict) or set(spec) - {"wait-for"}:
            problems.append(f"Wait for: only wait-for is supported in stage {stage}.")
            continue
        items = spec.get("wait-for") or []
        if not isinstance(items, list):
            problems.append(f"Wait for: wait-for of stage {stage} must be a list.")
            continue
        for item in items:
            count += 1
            if not isinstance(item, dict) or set(item) != {"node", "stage"}:
                problems.append("Wait for: each entry names a node and a stage.")
                continue
            if item["stage"] not in STAGES:
                problems.append(f"Wait for: {item['stage']} is not a stage.")
            if item["node"] == own_name:
                problems.append("Wait for: a node cannot wait for itself.")
            elif item["node"] not in names:
                problems.append(f"Wait for: {item['node']} is not a node of the lab.")
    if count > MAX_WAIT_FOR:
        problems.append(f"Wait for: at most {MAX_WAIT_FOR} entries.")
    return problems


def file_name_problem(name: str) -> str:
    """Return why ``name`` cannot name a node file, or ""."""
    if not FILE_NAME.match(name) or name in (".", ".."):
        return "use letters, digits, '.', '_' and '-' (at most 100), not starting with '.'"
    return ""


def decode_file_content(encoding: str, content: str) -> bytes | None:
    """Return the bytes of a payload file (``text`` or ``base64``), or None when invalid."""
    if encoding == "text":
        return content.encode()
    try:
        return base64.b64decode(content, validate=True)
    except ValueError:
        return None


def encode_file_content(data: bytes) -> tuple[str, str]:
    """Return ``(encoding, content)`` of a file for the payload: text when it is UTF-8."""
    if b"\x00" not in data:
        try:
            return "text", data.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return "base64", base64.b64encode(data).decode("ascii")


# Effective values: the node override, else the template default.


def node_type(node: Node) -> str:
    """Return the containerlab ``type`` of ``node`` ("" for the kind default)."""
    return node.clab_type or node.template.clab_type


def node_credentials(node: Node) -> dict[str, str] | None:
    """Return the ``credentials`` of ``node`` (``username``, ``password``), or None."""
    for owner in (node, node.template):
        if owner.credentials_username:
            credentials = {"username": owner.credentials_username}
            if password := owner.credentials_password:
                credentials["password"] = password
            return credentials
    return None


def node_license(node: Node) -> str:
    """Return the license text ``node`` starts with: its own, else the template's ("")."""
    return node.get_license() if node.license_encrypted else node.template.get_license()


def license_path(node_name: str) -> str:
    """Return ``licenses/<node>.lic``, where a start writes the license of a node."""
    return f"{LICENSE_FOLDER}/{node_name}.lic"


def license_files(nodes: Iterable[Node]) -> dict[str, tuple[str, bytes]]:
    """Return ``{node name: (path, content)}`` for the nodes that start with a license."""
    files = {}
    for node in nodes:
        text = node_license(node)
        if text:
            files[node.name] = (license_path(node.name), text.encode())
    return files


def node_files(lab) -> dict[int, list[NodeFile]]:
    """Return the files of each node of ``lab``, by node id, in name order."""
    files: dict[int, list[NodeFile]] = {}
    rows = NodeFile.objects.filter(node__lab=lab).select_related("node").order_by("name")
    for row in rows:
        files.setdefault(row.node_id, []).append(row)
    return files


def lab_file_contents(lab) -> list[tuple[str, bytes]]:
    """Return ``(path in the lab folder, content)`` of every node file of ``lab``."""
    return [(row.lab_path, bytes(row.content)) for rows in node_files(lab).values() for row in rows]


def extra_yaml(
    node: Node,
    files: list[NodeFile],
    startup_file: str | None,
    license_file: str | None,
) -> dict[str, Any]:
    """Return the advanced keys for the ``topology.nodes`` entry of ``node``, in order.

    ``startup_file``: the ``startup-config`` the entry has (None: none); ``license_file``: the
    path of the license a start writes (None: no ``license:``, as in the Export).
    """
    entry: dict[str, Any] = {}
    if license_file:
        entry["license"] = license_file
    if credentials := node_credentials(node):
        entry["credentials"] = credentials
    if startup_file and (
        node.enforce_startup_config or node.startup_choice == Node.StartupChoice.VERSION
    ):
        entry["enforce-startup-config"] = True
    if node.suppress_startup_config:
        entry["suppress-startup-config"] = True
    if node.startup_delay:
        entry["startup-delay"] = node.startup_delay
    if node.stages:
        entry["stages"] = {stage: node.stages[stage] for stage in STAGES if node.stages.get(stage)}
    if node.entrypoint:
        entry["entrypoint"] = node.entrypoint
    if node.cmd:
        entry["cmd"] = node.cmd
    if files:
        entry["binds"] = [
            f"{row.lab_path}:{row.path}{':ro' if row.read_only else ''}" for row in files
        ]
    for key in sorted(node.advanced or {}):
        entry[key] = node.advanced[key]
    return entry


def payload_files(rows: Iterable[NodeFile]) -> list[dict]:
    """Return the ``files`` of a node in the studio payload."""
    out = []
    for row in rows:
        encoding, content = encode_file_content(bytes(row.content))
        out.append(
            {
                "id": row.pk,
                "name": row.name,
                "path": row.path,
                "read_only": row.read_only,
                "encoding": encoding,
                "content": content,
            }
        )
    return out


def payload_license(node: Node) -> dict | None:
    """Return the ``license`` of a node in the payload: its file name only, never the text."""
    if not node.license_encrypted:
        return None
    return {"filename": node.license_filename or "license"}


def check_file_limits(count: int) -> str:
    """Return why a node cannot have ``count`` files, or ""."""
    return f"At most {MAX_NODE_FILES} files per node." if count > MAX_NODE_FILES else ""
