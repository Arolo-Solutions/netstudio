"""The studio payload: parsed into typed specs in one place, and built from a lab.

One format serves the body of ``PUT /labs/<id>/topology`` and ``POST /labs/<id>/validate``, the
lab JSON embedded in the studio page and ``tests/topologies/*.json``. ``parse_payload`` checks
the shape and the types only (a bad shape is a client bug: ``PayloadError``, HTTP 400); the
rules a user can break are checked by ``validate()``, which reports them on the element.

The fields the studio inspector types as text (``cpu``, ``memory_mb``, ``env``, ``exec``,
``stages``, ``startup_delay``, ``advanced`` of a node, ``node_port`` of a forward, ``mtu`` of a
link) take the typed value or the text as typed: the text is read here, and a
value that cannot be read is never a ``PayloadError`` but a blocking issue on its field
(``shape_issues``), reported by ``validate()``; the save is refused while one is left.

Ids of stored rows are integers; a new element carries a client id, a string starting with
``new-``, unique in the payload. Read-only fields sent by the server (forward ``status``,
volume ``size_bytes``, ``status`` and ``on_host``, node ``runtime_state``, lab
``mgmt_subnet``, stack ``stack_name`` and ``logo``) are ignored.

Stack instances are listed in ``stacks`` (``{"id", "stack": <slug>, "name"}``);
a member node carries ``stack`` (the instance id) and ``stack_member`` (its member name).
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from apps.catalog.services.templates import default_forwards
from apps.labs.models import Lab, LabStack, Node, NodeVolume, PortForward
from apps.labs.services.node_options import (
    node_files,
    parse_advanced_text,
    payload_files,
    payload_license,
)

#: A stored row id, or a client id (``new-1``) for an element not saved yet.
ElementId = int | str

#: Prefix of the client ids of new elements.
CLIENT_ID_PREFIX = "new-"


class PayloadError(ValueError):
    """The payload does not have the shape of a studio payload."""


@dataclass(frozen=True)
class ForwardSpec:
    """A port forward rule of a node."""

    id: ElementId
    node_port: int
    protocol: str
    host_port: int | None
    description: str = ""
    #: ``none``, ``http``, ``https`` (issue #4); empty: inherited (``forwards.default_web``).
    web: str = ""
    #: Why the node port typed could not be read ("" when it could; ``node_port`` is then 0).
    port_error: str = ""


@dataclass(frozen=True)
class VolumeSpec:
    """A volume of an app node."""

    id: ElementId
    name: str
    path: str


@dataclass(frozen=True)
class FileSpec:
    """A file of a node, bound into its container (``NodeFile``)."""

    id: ElementId
    name: str
    path: str
    read_only: bool = True
    encoding: str = "text"
    content: str = ""


@dataclass(frozen=True)
class NodeSpec:
    """A node, with its forwards and volumes."""

    id: ElementId
    name: str
    template: str
    image_reference: str
    cpu: Decimal
    memory_mb: int
    label: str = ""
    #: NetMap icon chosen for this node; "" draws the template icon.
    icon: str = ""
    env: dict[str, str] = field(default_factory=dict)
    exec: tuple[str, ...] = ()
    # Advanced containerlab parameters (``labs.services.node_options``).
    type: str = ""
    credentials_username: str = ""
    credentials_password: str = ""
    #: License: None for none; a file name alone keeps the stored file; with ``license_content``
    #: the file is replaced.
    license_filename: str | None = None
    license_content: str | None = None
    entrypoint: str = ""
    cmd: str = ""
    startup_delay: int = 0
    stages: dict = field(default_factory=dict)
    enforce_startup_config: bool = False
    suppress_startup_config: bool = False
    advanced: dict = field(default_factory=dict)
    #: Fields typed as text that could not be read: ``(field, code, message)``. The field then
    #: holds a neutral value (0, empty) that ``validate()`` does not check further.
    shape_issues: tuple[tuple[str, str, str], ...] = ()
    files: tuple[FileSpec, ...] = ()
    startup_choice: str = Node.StartupChoice.LATEST
    startup_version: int | None = None
    mgmt_on: bool = True
    mgmt_mode: str = Node.MgmtMode.AUTO
    mgmt_ipv4: str | None = None
    x: float = 0.0
    y: float = 0.0
    forwards: tuple[ForwardSpec, ...] = ()
    volumes: tuple[VolumeSpec, ...] = ()
    #: The stack instance the node is a member of (payload id), and its member name.
    stack: ElementId | None = None
    stack_member: str = ""

    @property
    def unreadable(self) -> set[str]:
        """The fields whose typed text could not be read (``shape_issues``)."""
        return {name for name, _code, _message in self.shape_issues}

    @property
    def fixed_ipv4(self) -> str | None:
        """The fixed management address; None for an automatic one."""
        return self.mgmt_ipv4 if self.mgmt_mode == Node.MgmtMode.FIXED else None


@dataclass(frozen=True)
class LinkSpec:
    """A link between two node interfaces; the nodes are given by their payload id."""

    id: ElementId
    a_node: ElementId
    a_interface: str
    b_node: ElementId
    b_interface: str
    label: str = ""
    mtu: int | None = None
    #: Fields typed as text that could not be read: ``(field, code, message)`` (``mtu``).
    shape_issues: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class StackSpec:
    """A stack instance: the stack (slug) and the instance name."""

    id: ElementId
    stack: str
    name: str


@dataclass(frozen=True)
class Topology:
    """A parsed studio payload."""

    expected_version: int | None
    mgmt_outbound: bool
    update_images_at_start: bool
    nodes: tuple[NodeSpec, ...]
    links: tuple[LinkSpec, ...]
    layout: dict
    stacks: tuple[StackSpec, ...] = ()

    def node(self, node_id: ElementId) -> NodeSpec | None:
        """Return the node with payload id ``node_id``, or None."""
        return next((node for node in self.nodes if node.id == node_id), None)

    def stack(self, stack_id: ElementId) -> StackSpec | None:
        """Return the stack instance with payload id ``stack_id``, or None."""
        return next((stack for stack in self.stacks if stack.id == stack_id), None)

    def members(self, stack_id: ElementId) -> list[NodeSpec]:
        """Return the member nodes of the stack instance ``stack_id``."""
        return [node for node in self.nodes if node.stack == stack_id]


def new_node(template) -> dict:
    """Return the node a template gives a new node, in the payload format, without its
    ``id``, ``name`` and position, nor the ``id`` of its forwards and volumes: the template
    image, resources, environment, proposed port forwards and, for apps, volumes, and the
    defaults of every other field. The studio adds it as it is (``template_data``), the MCP
    tool ``add_node`` too."""
    return {
        "template": template.slug,
        "image_reference": template.default_image,
        "label": "",
        "icon": "",
        "cpu": float(template.cpu),
        "memory_mb": template.memory_mb,
        "env": {item.key: item.value for item in template.env.all()},
        "exec": [],
        "type": "",
        "credentials": {"username": "", "password": ""},
        "license": None,
        "entrypoint": "",
        "cmd": "",
        "startup_delay": 0,
        "stages": {},
        "enforce_startup_config": False,
        "suppress_startup_config": False,
        "advanced": {},
        "files": [],
        "startup_choice": Node.StartupChoice.LATEST.value,
        "startup_version": None,
        "mgmt_on": True,
        "mgmt_mode": Node.MgmtMode.AUTO.value,
        "mgmt_ipv4": None,
        "forwards": [
            {
                "node_port": rule["port"],
                "protocol": rule["protocol"],
                "host_port": None,
                "description": rule["description"],
                **({"web": rule["web"]} if rule.get("web") else {}),
            }
            for rule in default_forwards(template)
        ],
        "volumes": [{"name": volume.name, "path": volume.path} for volume in template.volumes.all()]
        if template.is_app
        else [],
    }


def target(kind: str, element_id: ElementId) -> str:
    """Return the target of an issue: ``node:41``, ``link:new-1``."""
    return f"{kind}:{element_id}"


def is_client_id(element_id: ElementId) -> bool:
    """True for the client id of an element not saved yet."""
    return isinstance(element_id, str)


def parse_payload(data: Any) -> Topology:
    """Parse a studio payload. Raises ``PayloadError`` on a wrong shape or type."""
    _require(isinstance(data, dict), "The payload must be a JSON object.")
    seen: set[tuple[str, ElementId]] = set()
    lab = data.get("lab") or {}
    _require(isinstance(lab, dict), "lab must be an object.")
    stacks = tuple(
        _parse_stack(item, f"stacks[{index}]", seen)
        for index, item in enumerate(_list(data, "stacks", "payload"))
    )
    nodes = tuple(
        _parse_node(item, f"nodes[{index}]", seen)
        for index, item in enumerate(_list(data, "nodes", "payload"))
    )
    links = tuple(
        _parse_link(item, f"links[{index}]", seen)
        for index, item in enumerate(_list(data, "links", "payload"))
    )
    layout = data.get("layout") or {}
    _require(isinstance(layout, dict), "layout must be an object.")
    return Topology(
        expected_version=_optional_int(data, "expected_version", "payload"),
        mgmt_outbound=_bool(lab, "mgmt_outbound", "lab", default=True),
        update_images_at_start=_bool(lab, "update_images_at_start", "lab", default=False),
        nodes=nodes,
        links=links,
        layout=layout,
        stacks=stacks,
    )


def lab_payload(lab: Lab) -> dict:
    """Return the stored topology of ``lab`` in the payload format, read-only fields included.

    This is the lab JSON embedded in the studio page; parsing it back gives the stored topology.
    Volumes waiting for their removal on the host are left out, and so are the rules pending
    removal of a lab that is not deployed (its containers are gone: the next start drops them,
    as the Access tab shows).
    """
    nodes = lab.nodes.select_related("template").order_by("name", "id")
    forwards: dict[int, list[dict]] = {}
    rules = lab.port_forwards.order_by("node_port", "protocol", "id")
    if not lab.is_deployed:
        rules = rules.exclude(status=PortForward.Status.PENDING_REMOVE)
    for rule in rules:
        forwards.setdefault(rule.node_id, []).append(
            {
                "id": rule.pk,
                "node_port": rule.node_port,
                "protocol": rule.protocol,
                "host_port": rule.host_port,
                "description": rule.description,
                "web": rule.web,
                "status": rule.status,
            }
        )
    volumes: dict[int, list[dict]] = {}
    live_volumes = lab.volumes.filter(node__isnull=False).exclude(
        status=NodeVolume.Status.REMOVE_PENDING
    )
    for volume in live_volumes.order_by("id"):
        volumes.setdefault(volume.node_id, []).append(
            {
                "id": volume.pk,
                "name": volume.name,
                "path": volume.path,
                "status": volume.status,
                "size_bytes": volume.size_bytes,
                "on_host": volume.created_on_host_at is not None,
            }
        )
    files = node_files(lab)
    instances = LabStack.objects.filter(lab=lab).select_related("stack").order_by("name", "id")
    return {
        "expected_version": lab.topology_version,
        "lab": {
            "mgmt_outbound": lab.mgmt_outbound,
            "update_images_at_start": lab.update_images_at_start,
            "mgmt_subnet": lab.mgmt_subnet or None,
        },
        "nodes": [_node_payload(node, forwards, volumes, files) for node in nodes],
        "links": [
            {
                "id": link.pk,
                "a_node": link.a_node_id,
                "a_interface": link.a_interface,
                "b_node": link.b_node_id,
                "b_interface": link.b_interface,
                "label": link.label,
                "mtu": link.mtu,
            }
            for link in lab.links.order_by("id")
        ],
        "layout": lab.layout or {},
        # Stack instances; their secrets never leave the server.
        "stacks": [
            {
                "id": instance.pk,
                "stack": instance.stack.slug,
                "name": instance.name,
                "stack_name": instance.stack.name,
                "logo": instance.stack.logo,
            }
            for instance in instances
        ],
    }


def _node_payload(node: Node, forwards: dict, volumes: dict, files: dict) -> dict:
    """Return one stored node in the payload format (never its license text)."""
    return {
        "id": node.pk,
        "name": node.name,
        "template": node.template.slug,
        "image_reference": node.image_reference,
        "label": node.label,
        "icon": node.icon,
        "cpu": float(node.cpu),
        "memory_mb": node.memory_mb,
        "env": node.env or {},
        "exec": list(node.exec or []),
        "type": node.clab_type,
        "credentials": {
            "username": node.credentials_username,
            "password": node.credentials_password if node.credentials_username else "",
        },
        "license": payload_license(node),
        "entrypoint": node.entrypoint,
        "cmd": node.cmd,
        "startup_delay": node.startup_delay,
        "stages": node.stages or {},
        "enforce_startup_config": node.enforce_startup_config,
        "suppress_startup_config": node.suppress_startup_config,
        "advanced": node.advanced or {},
        "files": payload_files(files.get(node.pk, [])),
        "startup_choice": node.startup_choice,
        "startup_version": node.startup_version_id,
        "mgmt_on": node.mgmt_on,
        "mgmt_mode": node.mgmt_mode,
        "mgmt_ipv4": node.mgmt_ipv4,
        "x": node.x,
        "y": node.y,
        "runtime_state": node.runtime_state,
        "forwards": forwards.get(node.pk, []),
        "volumes": volumes.get(node.pk, []),
        "stack": node.stack_id,
        "stack_member": node.stack_member,
    }


# Fields typed as text in the studio: the typed value, or the text as typed.

#: A "Wait for" line: ``node:stage``, or ``<own stage>: node:stage``.
_WAIT_FOR_LINE = re.compile(r"^(?:([a-z-]+):\s+)?([A-Za-z0-9-]+):([a-z-]+)\Z")


def read_number(value: Any) -> Decimal | None:
    """Return ``value`` as a finite ``Decimal``: a JSON number, or a text such as ``1.5`` or
    ``1,5`` (a comma for the decimal point). None when it is not a number."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    text = value.strip().replace(",", ".", 1) if isinstance(value, str) else str(value)
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def read_whole(value: Any) -> int | None:
    """Return ``value`` as a whole number (``read_number`` without a fraction), or None."""
    number = read_number(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _read_field(issues: list, name: str, value: Any, label: str, unit: str) -> int | None:
    """Read the whole number of the field ``name``; add its issue to ``issues`` when it is not
    one (``not_a_number``, or ``not_whole`` for a number with a fraction)."""
    whole = read_whole(value)
    if whole is None:
        if read_number(value) is None:
            issues.append((name, "not_a_number", f"{label}: enter a number."))
        else:
            issues.append((name, "not_whole", f"{label}: enter a whole number of {unit}."))
    return whole


def read_env(value: Any, issues: list) -> dict[str, str]:
    """Read the environment of a node: a map of names to texts, or ``KEY=value`` lines (blank
    lines skipped, name and value trimmed). A line without ``=`` and a name set twice are
    issues of the field ``env``; the other lines are kept."""
    if value is None:
        return {}
    if isinstance(value, dict):
        if all(isinstance(key, str) and isinstance(text, str) for key, text in value.items()):
            return dict(value)
        issues.append(("env", "invalid_env", "Environment: expected a map of names to texts."))
        return {}
    if not isinstance(value, str):
        issues.append(("env", "invalid_env", "Environment: expected KEY=value lines."))
        return {}
    env: dict[str, str] = {}
    for raw in value.split("\n"):
        line = raw.strip()
        if not line:
            continue
        key, equals, text = line.partition("=")
        if not equals:
            issues.append(("env", "invalid_env_line", f'Environment: "{line}" is not KEY=value.'))
            continue
        key = key.strip()
        if key in env:
            issues.append(
                ("env", "env_set_twice", f"Environment: {key or '(no name)'} is set twice.")
            )
            continue
        env[key] = text.strip()
    return env


def read_exec(value: Any, issues: list) -> tuple[str, ...]:
    """Read the exec commands of a node: a list of texts, or one command per line (each line
    trimmed, blank lines dropped)."""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(line.strip() for line in value.split("\n") if line.strip())
    if isinstance(value, list) and all(isinstance(command, str) for command in value):
        return tuple(value)
    issues.append(("exec", "invalid_exec", "Exec commands: expected one command per line."))
    return ()


def read_wait_for(value: Any, issues: list) -> dict:
    """Read the ``stages`` of a node: the map of stages, or the "Wait for" lines typed in the
    studio, one per line: ``node:stage`` waits at the ``create`` stage of the node,
    ``<own stage>: node:stage`` at another one. A line of another shape is an issue of the
    field ``stages``; the stage names are checked by ``validate()`` (``stages_problems``)."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if not isinstance(value, str):
        issues.append(("stages", "invalid_wait_for", "Wait for: expected node:stage lines."))
        return {}
    stages: dict[str, dict] = {}
    for raw in value.split("\n"):
        line = raw.strip()
        if not line:
            continue
        match = _WAIT_FOR_LINE.match(line)
        if match is None:
            issues.append(
                (
                    "stages",
                    "invalid_wait_for",
                    f'Wait for: "{line}" is not node:stage (or own-stage: node:stage).',
                )
            )
            continue
        own, node, stage = match.group(1) or "create", match.group(2), match.group(3)
        stages.setdefault(own, {"wait-for": []})["wait-for"].append({"node": node, "stage": stage})
    return stages


# Parsing helpers. ``where`` names the element in the error message (``nodes[2]``).


def _require(condition: bool, message: str) -> None:
    """Raise ``PayloadError`` with ``message`` unless ``condition``."""
    if not condition:
        raise PayloadError(message)


def _parse_node(item: Any, where: str, seen: set) -> NodeSpec:
    """Parse one node and its forwards and volumes."""
    _require(isinstance(item, dict), f"{where} must be an object.")
    node_id = _element_id(item, "node", where, seen)
    issues: list[tuple[str, str, str]] = []
    credentials = item.get("credentials") or {}
    _require(isinstance(credentials, dict), f"{where}.credentials must be an object.")
    license_value = item.get("license")
    _require(
        license_value is None or isinstance(license_value, dict),
        f"{where}.license must be an object or null.",
    )
    license_filename = license_content = None
    if license_value is not None:
        license_filename = _str(license_value, "filename", f"{where}.license", default="")
        license_content = _optional_str(license_value, "content", f"{where}.license")
        if "content" in license_value and license_content is None:
            license_content = ""
    advanced = item.get("advanced") or {}
    if isinstance(advanced, str):
        parsed, problem = parse_advanced_text(advanced)
        advanced = parsed if parsed is not None else {}
        if problem:
            issues.append(("advanced", "invalid_advanced", problem))
    elif not isinstance(advanced, dict):
        issues.append(
            ("advanced", "invalid_advanced", "Advanced: expected a map of containerlab keys.")
        )
        advanced = {}
    cpu = read_number(item.get("cpu"))
    if cpu is None:
        issues.append(("cpu", "not_a_number", "CPU: enter a number."))
    memory_mb = _read_field(issues, "memory_mb", item.get("memory_mb"), "Memory", "MB")
    delay = item.get("startup_delay")
    startup_delay = (
        0
        if delay is None or isinstance(delay, str) and not delay.strip()
        else _read_field(issues, "startup_delay", delay, "Startup delay", "seconds")
    )
    stack = None if item.get("stack") is None else _reference(item, "stack", where)
    return NodeSpec(
        id=node_id,
        name=_str(item, "name", where),
        template=_str(item, "template", where),
        image_reference=_str(item, "image_reference", where, default=""),
        label=_str(item, "label", where, default=""),
        icon=_str(item, "icon", where, default=""),
        cpu=cpu if cpu is not None else Decimal(0),
        memory_mb=memory_mb or 0,
        env=read_env(item.get("env"), issues),
        exec=read_exec(item.get("exec"), issues),
        type=_str(item, "type", where, default=""),
        credentials_username=_str(credentials, "username", f"{where}.credentials", default=""),
        credentials_password=_str(credentials, "password", f"{where}.credentials", default=""),
        license_filename=license_filename,
        license_content=license_content,
        entrypoint=_str(item, "entrypoint", where, default=""),
        cmd=_str(item, "cmd", where, default=""),
        startup_delay=startup_delay or 0,
        stages=read_wait_for(item.get("stages"), issues),
        enforce_startup_config=_bool(item, "enforce_startup_config", where, default=False),
        suppress_startup_config=_bool(item, "suppress_startup_config", where, default=False),
        advanced=dict(advanced),
        shape_issues=tuple(issues),
        files=tuple(
            _parse_file(item_file, f"{where}.files[{index}]", seen)
            for index, item_file in enumerate(_list(item, "files", where))
        ),
        startup_choice=_choice(item, "startup_choice", where, Node.StartupChoice),
        startup_version=_optional_int(item, "startup_version", where),
        mgmt_on=_bool(item, "mgmt_on", where, default=True),
        mgmt_mode=_choice(item, "mgmt_mode", where, Node.MgmtMode),
        mgmt_ipv4=_optional_str(item, "mgmt_ipv4", where),
        x=_float(item, "x", where),
        y=_float(item, "y", where),
        forwards=tuple(
            _parse_forward(forward, f"{where}.forwards[{index}]", seen)
            for index, forward in enumerate(_list(item, "forwards", where))
        ),
        volumes=tuple(
            _parse_volume(volume, f"{where}.volumes[{index}]", seen)
            for index, volume in enumerate(_list(item, "volumes", where))
        ),
        stack=stack,
        stack_member=_str(item, "stack_member", where, default="") if stack is not None else "",
    )


def _parse_stack(item: Any, where: str, seen: set) -> StackSpec:
    """Parse one stack instance."""
    # ``packs`` (the packs of an instance, from an older studio) is ignored: the lab holds them.
    _require(isinstance(item, dict), f"{where} must be an object.")
    return StackSpec(
        id=_element_id(item, "stack", where, seen),
        stack=_str(item, "stack", where),
        name=_str(item, "name", where),
    )


def _parse_forward(item: Any, where: str, seen: set) -> ForwardSpec:
    """Parse one port forward rule."""
    _require(isinstance(item, dict), f"{where} must be an object.")
    port = read_whole(item.get("node_port"))
    return ForwardSpec(
        id=_element_id(item, "forward", where, seen),
        node_port=port or 0,
        protocol=_choice(item, "protocol", where, PortForward.Protocol),
        host_port=_optional_int(item, "host_port", where),
        description=_str(item, "description", where, default=""),
        web=_web(item, where, _choice(item, "protocol", where, PortForward.Protocol)),
        port_error="" if port is not None else "Node port: enter a whole number.",
    )


def _web(item: dict, where: str, protocol: str) -> str:
    """Read the ``web`` of a forward: a ``PortForward.Web`` value, or empty (absent or null).
    A UDP port is never a web app."""
    value = item.get("web") or ""
    _require(
        value in ("", *PortForward.Web.values),
        f"{where}.web must be one of {', '.join(PortForward.Web.values)}.",
    )
    _require(
        value in ("", PortForward.Web.NONE) or protocol == PortForward.Protocol.TCP,
        f"{where}.web: a UDP port is never a web app.",
    )
    return value


def _parse_volume(item: Any, where: str, seen: set) -> VolumeSpec:
    """Parse one volume."""
    _require(isinstance(item, dict), f"{where} must be an object.")
    return VolumeSpec(
        id=_element_id(item, "volume", where, seen),
        name=_str(item, "name", where),
        path=_str(item, "path", where),
    )


def _parse_file(item: Any, where: str, seen: set) -> FileSpec:
    """Parse one node file."""
    _require(isinstance(item, dict), f"{where} must be an object.")
    encoding = item.get("encoding") or "text"
    _require(encoding in ("text", "base64"), f"{where}.encoding must be text or base64.")
    return FileSpec(
        id=_element_id(item, "file", where, seen),
        name=_str(item, "name", where),
        path=_str(item, "path", where),
        read_only=_bool(item, "read_only", where, default=True),
        encoding=encoding,
        content=_str(item, "content", where, default=""),
    )


def _parse_link(item: Any, where: str, seen: set) -> LinkSpec:
    """Parse one link."""
    _require(isinstance(item, dict), f"{where} must be an object.")
    issues: list[tuple[str, str, str]] = []
    mtu = item.get("mtu")
    if mtu is not None and not (isinstance(mtu, str) and not mtu.strip()):
        mtu = _read_field(issues, "mtu", mtu, "MTU", "bytes")
    else:
        mtu = None
    return LinkSpec(
        id=_element_id(item, "link", where, seen),
        a_node=_reference(item, "a_node", where),
        a_interface=_str(item, "a_interface", where),
        b_node=_reference(item, "b_node", where),
        b_interface=_str(item, "b_interface", where),
        label=_str(item, "label", where, default=""),
        mtu=mtu,
        shape_issues=tuple(issues),
    )


def _element_id(item: dict, kind: str, where: str, seen: set) -> ElementId:
    """Read the ``id`` of an element: unique per kind, a client id unique in the payload."""
    value = _reference(item, "id", where)
    key = ("client", value) if is_client_id(value) else (kind, value)
    _require(key not in seen, f"{where}.id {value!r} is used twice.")
    seen.add(key)
    return value


def _reference(item: dict, key: str, where: str) -> ElementId:
    """Read a row id (positive integer) or a client id (``new-...``)."""
    value = item.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    _require(
        isinstance(value, str)
        and value.startswith(CLIENT_ID_PREFIX)
        and len(value) > len(CLIENT_ID_PREFIX),
        f"{where}.{key} must be a row id or a client id starting with {CLIENT_ID_PREFIX!r}.",
    )
    return value


def _list(item: dict, key: str, where: str) -> list:
    """Read an optional list (missing or null: empty)."""
    value = item.get(key)
    if value is None:
        return []
    _require(isinstance(value, list), f"{where}.{key} must be a list.")
    return value


def _str(item: dict, key: str, where: str, default: str | None = None) -> str:
    """Read a string; required unless ``default`` is given (null then means the default)."""
    value = item.get(key)
    if value is None and default is not None:
        return default
    _require(isinstance(value, str), f"{where}.{key} must be a string.")
    return value


def _optional_str(item: dict, key: str, where: str) -> str | None:
    """Read a string or null; an empty string counts as null."""
    value = item.get(key)
    if value is None or value == "":
        return None
    _require(isinstance(value, str), f"{where}.{key} must be a string or null.")
    return value


def _int(item: dict, key: str, where: str) -> int:
    """Read a required integer."""
    value = item.get(key)
    _require(
        isinstance(value, int) and not isinstance(value, bool), f"{where}.{key} must be an integer."
    )
    return value


def _optional_int(item: dict, key: str, where: str) -> int | None:
    """Read an integer or null."""
    if item.get(key) is None:
        return None
    return _int(item, key, where)


def _float(item: dict, key: str, where: str) -> float:
    """Read a number (missing: 0)."""
    value = item.get(key, 0)
    _require(
        isinstance(value, int | float) and not isinstance(value, bool),
        f"{where}.{key} must be a number.",
    )
    return float(value)


def _bool(item: dict, key: str, where: str, *, default: bool) -> bool:
    """Read a boolean (missing or null: ``default``)."""
    value = item.get(key)
    if value is None:
        return default
    _require(isinstance(value, bool), f"{where}.{key} must be true or false.")
    return value


def _choice(item: dict, key: str, where: str, choices) -> str:
    """Read one of the values of ``choices`` (missing or null: the first one)."""
    value = item.get(key)
    if value is None:
        return choices.values[0]
    _require(value in choices.values, f"{where}.{key} must be one of {', '.join(choices.values)}.")
    return value
