"""Reading the JSON bodies the daemon sends. The contract is in ``tests/contract/``.

Each function returns typed values or raises ``BadPayload`` with a message for the daemon log.
"""

import base64
import re
from dataclasses import dataclass, field
from typing import Any

#: Keys of a facts object (``apps/hosts/facts.py``); others are dropped.
FACT_KEYS = (
    "cpu_count",
    "cpu_percent",
    "memory_total_bytes",
    "memory_free_bytes",
    "disk_total_bytes",
    "disk_free_bytes",
    "kernel",
    "docker_ok",
    "docker_error",
    "isolation_ok",
    "isolation_error",
    "virtualization",
    "user_namespace",
    "kvm",
    "inotify_max_user_instances",
    "inotify_max_user_watches",
    "destroy_checks_lab_id",
)
#: Longest version string kept (``Host.daemon_version`` and the other version fields).
MAX_VERSION = 32
#: Most log lines in one ``/log`` call (the daemon batches every 500 ms).
MAX_LOG_LINES = 1000


class BadPayload(Exception):
    """The body does not match the contract."""


@dataclass(frozen=True)
class Report:
    """What the daemon says about its host: versions and facts (enroll, heartbeat, host.facts)."""

    daemon_version: str
    docker_version: str
    clab_version: str
    facts: dict[str, Any] = field(default_factory=dict)


def _string(data: dict[str, Any], key: str, *, required: bool = False, limit: int = 0) -> str:
    """Return ``data[key]`` as a string; missing or null gives an empty string."""
    value = data.get(key)
    if value is None:
        if required:
            raise BadPayload(f"'{key}' is required.")
        return ""
    if not isinstance(value, str):
        raise BadPayload(f"'{key}' must be a string.")
    if required and not value:
        raise BadPayload(f"'{key}' must not be empty.")
    return value[:limit] if limit else value


def _object(data: dict[str, Any], key: str) -> dict[str, Any]:
    """Return ``data[key]`` as an object; missing or null gives an empty one."""
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise BadPayload(f"'{key}' must be an object.")
    return value


def _id(value: Any, what: str) -> int:
    """Return ``value`` as a positive integer id."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BadPayload(f"{what} must be a positive integer.")
    return value


def renamed(data: dict[str, Any], key: str, old: str) -> str:
    """Return ``key``, or ``old`` when only that one is in ``data``.

    ``old`` is the name of the key before the rename of the agent to the daemon (2026-11-03),
    still sent by the daemons not upgraded yet.
    """
    return old if key not in data and old in data else key


def read_report(data: dict[str, Any]) -> Report:
    """Read the versions and facts of an enroll, heartbeat or ``host.facts`` result."""
    facts = _object(data, "facts")
    return Report(
        daemon_version=_string(
            data, renamed(data, "daemon_version", "agent_version"), required=True, limit=MAX_VERSION
        ),
        docker_version=_string(data, "docker_version", limit=MAX_VERSION),
        clab_version=_string(data, "clab_version", limit=MAX_VERSION),
        facts={key: facts[key] for key in FACT_KEYS if key in facts},
    )


def read_enroll(data: dict[str, Any]) -> tuple[str, Report]:
    """Read an enroll body: the enrollment token and the report."""
    return _string(data, "token", required=True), read_report(data)


def read_running_jobs(data: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Read the ``jobs`` of a heartbeat: ``[{id, progress}]`` as ``{id: progress}``."""
    items = data.get("jobs")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise BadPayload("'jobs' must be a list.")
    running: dict[int, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            raise BadPayload("Each item of 'jobs' must be an object.")
        running[_id(item.get("id"), "A job id")] = _object(item, "progress")
    return running


def read_job_types(data: dict[str, Any]) -> list[str]:
    """Read the ``job_types`` of a heartbeat: the job types the daemon handles.

    Missing (a daemon older than the field) gives an empty list.
    """
    items = data.get("job_types")
    if items is None:
        return []
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise BadPayload("'job_types' must be a list of strings.")
    return sorted({item[:64] for item in items})[:100]


def read_log_lines(data: dict[str, Any]) -> tuple[list[str], int | None]:
    """Read the ``lines`` of a job log call and ``seq``, the number of its first line.

    ``seq`` is optional (None): a daemon that numbers its lines lets NetStudio skip the ones a
    retried call sends again.
    """
    lines = data.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise BadPayload("'lines' must be a list of strings.")
    if len(lines) > MAX_LOG_LINES:
        raise BadPayload(f"At most {MAX_LOG_LINES} lines per call.")
    seq = data.get("seq")
    if seq is not None:
        seq = _id(seq, "'seq'")
    return lines, seq


def read_result(data: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """Read a job result: ``status`` (succeeded or failed), ``result`` and ``error``."""
    status = _string(data, "status", required=True)
    if status not in ("succeeded", "failed"):
        raise BadPayload("'status' must be 'succeeded' or 'failed'.")
    error = _string(data, "error")
    if status == "failed" and not error:
        raise BadPayload("A failed job needs an 'error' message.")
    return status, _object(data, "result"), error


def read_wait(value: str | None, default: int, maximum: int) -> int:
    """Read the ``wait`` query parameter of the long-poll, in seconds."""
    if value is None or value == "":
        return default
    try:
        seconds = int(value)
    except ValueError:
        raise BadPayload("'wait' must be a number of seconds.") from None
    if not 0 <= seconds <= maximum:
        raise BadPayload(f"'wait' must be between 0 and {maximum}.")
    return seconds


def read_inventory(data: dict[str, Any]) -> dict[str, list[Any]]:
    """Read an inventory: lists of ``images``, ``labs``, ``containers``, ``volumes``, ``ports``,
    and ``networks`` when the daemon sends it (an older daemon leaves it out: the key is then
    absent, not empty).

    The content of each list is read by the inventory task.
    """
    inventory: dict[str, list[Any]] = {}
    for key in ("images", "labs", "containers", "volumes", "ports", "networks"):
        value = data.get(key)
        if value is None:
            if key == "networks":
                continue
            value = []
        if not isinstance(value, list):
            raise BadPayload(f"'{key}' must be a list.")
        inventory[key] = value
    return inventory


@dataclass(frozen=True)
class InventoryImage:
    """One image of the inventory: one reference (repository:tag) as Docker lists it.

    ``layers`` is the ``RootFS.Layers`` list of ``docker image inspect``.
    """

    reference: str
    id: str
    layers: tuple[str, ...]


def _strings(data: dict[str, Any], key: str) -> tuple[str, ...]:
    """Return ``data[key]`` as a tuple of strings; missing or null gives an empty tuple."""
    value = data.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise BadPayload(f"'{key}' must be a list of strings.")
    return tuple(value)


def read_inventory_images(items: list[Any]) -> list[InventoryImage]:
    """Read the ``images`` of an inventory: ``[{reference, id, size_bytes, layers}]``."""
    images = []
    for item in items:
        if not isinstance(item, dict):
            raise BadPayload("Each item of 'images' must be an object.")
        images.append(
            InventoryImage(
                reference=_string(item, "reference", required=True),
                id=_string(item, "id"),
                layers=_strings(item, "layers"),
            )
        )
    return images


#: Statuses of an image in the result of ``images.ensure`` and ``images.remove``.
ENSURE_STATUSES = ("loaded", "present", "error")
REMOVE_STATUSES = ("removed", "absent", "in_use", "error")


@dataclass(frozen=True)
class ImageOutcome:
    """What the daemon did with one image of an image job."""

    id: int
    status: str
    error: str


def read_image_outcomes(result: dict[str, Any], statuses: tuple[str, ...]) -> list[ImageOutcome]:
    """Read the ``images`` of an image job result: ``[{id, status, error}]``."""
    items = result.get("images")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise BadPayload("'images' must be a list.")
    outcomes = []
    for item in items:
        if not isinstance(item, dict):
            raise BadPayload("Each item of 'images' must be an object.")
        status = _string(item, "status", required=True)
        if status not in statuses:
            raise BadPayload(f"An image status must be one of {', '.join(statuses)}.")
        outcomes.append(
            ImageOutcome(
                id=_id(item.get("id"), "An image id"), status=status, error=_string(item, "error")
            )
        )
    return outcomes


@dataclass(frozen=True)
class InventoryContainer:
    """One containerlab container of the inventory: ``node`` of lab ``lab``."""

    id: str
    name: str
    state: str
    lab: str
    node: str
    #: ``clab-node-kind``, image id and ``clab-topo-file`` of the container ("" when not sent).
    kind: str = ""
    image_id: str = ""
    topology_file: str = ""
    #: Docker health of a running container and its SSH probe: "" and
    #: None when not sent (no healthcheck, not probed, older daemon).
    health: str = ""
    ssh_ready: bool | None = None
    #: TCP check of each published node port: None when not sent.
    service_ports: dict[str, bool] | None = None


#: A key of ``service_ports``: ``<node port>/tcp``.
#: A TCP port, or SNMP (161/udp, a GET of sysDescr).
_SERVICE_PORT = re.compile(r"[0-9]{1,5}/tcp|161/udp")
#: Most entries of one ``service_ports``.
MAX_SERVICE_PORTS = 64


def _service_ports(data: dict[str, Any]) -> dict[str, bool] | None:
    """Return ``data["service_ports"]`` checked: ``{"57400/tcp": true}``; missing gives None."""
    value = data.get("service_ports")
    if value is None:
        return None
    if not isinstance(value, dict) or len(value) > MAX_SERVICE_PORTS:
        raise BadPayload(f"'service_ports' must be an object of at most {MAX_SERVICE_PORTS} ports.")
    for key, answered in value.items():
        if not _SERVICE_PORT.fullmatch(str(key)) or not isinstance(answered, bool):
            raise BadPayload("'service_ports' maps '<port>/tcp' or '161/udp' to true or false.")
    return dict(value)


def _optional_bool(data: dict[str, Any], key: str) -> bool | None:
    """Return ``data[key]`` as a bool; missing or null gives None."""
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise BadPayload(f"'{key}' must be true or false.")
    return value


@dataclass(frozen=True)
class InventoryLab:
    """One containerlab lab of the inventory, with its containers.

    ``lab_id`` is the NetStudio lab the daemon recognised from the label of its management
    network, None for a lab NetStudio did not deploy. For such a lab,
    ``topology_file`` is its topology file on the host and ``topology_nodes`` the nodes that
    file declares (empty when the daemon could not read it, or an older daemon).
    """

    name: str
    lab_id: int | None
    network: str
    subnet: str
    containers: tuple[InventoryContainer, ...]
    topology_file: str = ""
    topology_nodes: tuple[str, ...] = ()


def _objects(items: list[Any], key: str) -> list[dict[str, Any]]:
    """Return the items of the inventory list ``key``, checked to be objects."""
    if not all(isinstance(item, dict) for item in items):
        raise BadPayload(f"Each item of '{key}' must be an object.")
    return items


def read_inventory_labs(inventory: dict[str, list[Any]]) -> list[InventoryLab]:
    """Read the ``labs`` and ``containers`` of an inventory, the containers grouped by lab.

    Lab: ``{name, netstudio_lab_id, nodes, network, subnet, topology_file, topology_nodes}``;
    container: ``{id, name, state, lab, node, kind, image_id, topology_file, health,
    ssh_ready, service_ports}`` (``node`` defaults to the container name; the topology and image
    keys are optional, and so are the readiness keys).
    """
    containers: dict[str, list[InventoryContainer]] = {}
    for item in _objects(inventory.get("containers", []), "containers"):
        name = _string(item, "name", required=True)
        container = InventoryContainer(
            id=_string(item, "id", limit=64),
            name=name,
            state=_string(item, "state", limit=32),
            lab=_string(item, "lab", required=True),
            node=_string(item, "node") or name,
            kind=_string(item, "kind", limit=64),
            image_id=_string(item, "image_id", limit=128),
            topology_file=_string(item, "topology_file", limit=1024),
            health=_string(item, "health", limit=16),
            ssh_ready=_optional_bool(item, "ssh_ready"),
            service_ports=_service_ports(item),
        )
        containers.setdefault(container.lab, []).append(container)
    labs = []
    for item in _objects(inventory.get("labs", []), "labs"):
        name = _string(item, "name", required=True)
        value = item.get("netstudio_lab_id")
        labs.append(
            InventoryLab(
                name=name,
                lab_id=None if value is None else _id(value, "'netstudio_lab_id'"),
                network=_string(item, "network", limit=128),
                subnet=_string(item, "subnet", limit=64),
                containers=tuple(containers.pop(name, [])),
                topology_file=_string(item, "topology_file", limit=1024),
                topology_nodes=_strings(item, "topology_nodes"),
            )
        )
    for name, items in containers.items():
        labs.append(InventoryLab(name, None, "", "", tuple(items)))
    return labs


@dataclass(frozen=True)
class InventoryVolume:
    """One volume of the inventory labelled ``netstudio.lab``.

    ``size_bytes`` and ``ref_count`` are None when Docker did not count them (``-1``);
    ``lab_id`` is None when the label is not a lab id.
    """

    name: str
    lab_id: int | None
    size_bytes: int | None
    ref_count: int | None


def _count(item: dict[str, Any], key: str) -> int | None:
    """Return a count of the inventory, None when missing or ``-1`` (not counted)."""
    value = item.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadPayload(f"'{key}' must be an integer.")
    return value if value >= 0 else None


def read_inventory_volumes(inventory: dict[str, list[Any]]) -> list[InventoryVolume]:
    """Read the ``volumes`` of an inventory: ``[{name, lab_id, size_bytes, ref_count}]``."""
    volumes = []
    for item in _objects(inventory.get("volumes", []), "volumes"):
        lab_id = item.get("lab_id")
        valid = isinstance(lab_id, int) and not isinstance(lab_id, bool) and lab_id > 0
        volumes.append(
            InventoryVolume(
                name=_string(item, "name", required=True, limit=255),
                lab_id=lab_id if valid else None,
                size_bytes=_count(item, "size_bytes"),
                ref_count=_count(item, "ref_count"),
            )
        )
    return volumes


#: Statuses of a volume in the result of ``volumes.remove``; the first two mean gone.
VOLUME_REMOVE_STATUSES = ("removed", "absent", "in_use", "error")
VOLUME_GONE_STATUSES = ("removed", "absent")


@dataclass(frozen=True)
class VolumeOutcome:
    """What the daemon did with one volume of a ``volumes.remove`` job."""

    docker_name: str
    status: str
    error: str

    @property
    def gone(self) -> bool:
        """True when the volume is no longer on the host (a missing one counts as removed)."""
        return self.status in VOLUME_GONE_STATUSES


def read_volume_outcomes(result: dict[str, Any]) -> list[VolumeOutcome]:
    """Read the ``volumes`` of a ``volumes.remove`` result: ``[{docker_name, status, error}]``."""
    items = result.get("volumes")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise BadPayload("'volumes' must be a list.")
    outcomes = []
    for item in _objects(items, "volumes"):
        status = _string(item, "status", required=True)
        if status not in VOLUME_REMOVE_STATUSES:
            raise BadPayload(f"A volume status must be one of {', '.join(VOLUME_REMOVE_STATUSES)}.")
        outcomes.append(
            VolumeOutcome(
                docker_name=_string(item, "docker_name", required=True),
                status=status,
                error=_string(item, "error"),
            )
        )
    return outcomes


@dataclass(frozen=True)
class HostTopology:
    """The result of ``lab.read_topology``: a lab started by hand, read on its host.

    ``configs`` are the startup-config files of the nodes (text), ``config_errors`` why a file
    named by the topology could not be taken; ``images`` and ``addresses`` the image id and
    the management address of each container.
    """

    topology_file: str
    topology: str
    configs: dict[str, str]
    config_errors: dict[str, str]
    images: dict[str, str]
    addresses: dict[str, str]
    #: Files the topology binds into nodes or names as a license, by the reference written in
    #: the file, and why one could not be read. Optional in the result.
    files: dict[str, bytes] = field(default_factory=dict)
    file_errors: dict[str, str] = field(default_factory=dict)


def _string_map(data: dict[str, Any], key: str) -> dict[str, str]:
    """Return ``data[key]`` as an object of strings; missing or null gives an empty one."""
    value = _object(data, key)
    if not all(isinstance(item, str) for item in value.values()):
        raise BadPayload(f"Each value of '{key}' must be a string.")
    return {str(name): item for name, item in value.items()}


def read_host_topology(result: dict[str, Any]) -> HostTopology:
    """Read the result of ``lab.read_topology`` (``tests/contract/read-topology.json``)."""
    return HostTopology(
        topology_file=_string(result, "topology_file", required=True),
        topology=_string(result, "topology", required=True),
        configs=_string_map(result, "configs"),
        config_errors=_string_map(result, "config_errors"),
        images=_string_map(result, "images"),
        addresses=_string_map(result, "addresses"),
        files=_base64_map(result, "files"),
        file_errors=_string_map(result, "file_errors"),
    )


def _base64_map(data: dict[str, Any], key: str) -> dict[str, bytes]:
    """Return ``data[key]`` (an object of base64 strings) decoded; missing gives an empty one."""
    decoded = {}
    for name, item in _string_map(data, key).items():
        try:
            decoded[name] = base64.b64decode(item, validate=True)
        except ValueError:
            raise BadPayload(f"'{key}.{name}' is not base64.") from None
    return decoded


#: Most containers read from one readiness report.
MAX_READINESS_CONTAINERS = 2000


@dataclass(frozen=True)
class ReadinessContainer:
    """One container of a readiness report (``POST /readiness``).

    ``lab_id`` is the NetStudio lab of the label of its management network, None without it.
    """

    lab: str
    lab_id: int | None
    node: str
    state: str
    health: str
    ssh_ready: bool | None
    service_ports: dict[str, bool] | None = None


def read_readiness(data: dict[str, Any]) -> list[ReadinessContainer]:
    """Read a readiness report: ``{"containers": [{id, lab, lab_id, node, state, health,
    ssh_ready, service_ports}]}`` (``tests/contract/readiness.json``)."""
    items = data.get("containers")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise BadPayload("'containers' must be a list.")
    if len(items) > MAX_READINESS_CONTAINERS:
        raise BadPayload(f"At most {MAX_READINESS_CONTAINERS} containers per report.")
    containers = []
    for item in _objects(items, "containers"):
        lab_id = item.get("lab_id")
        containers.append(
            ReadinessContainer(
                lab=_string(item, "lab", required=True, limit=128),
                lab_id=None if lab_id is None else _id(lab_id, "'lab_id'"),
                node=_string(item, "node", required=True, limit=128),
                state=_string(item, "state", limit=32),
                health=_string(item, "health", limit=16),
                ssh_ready=_optional_bool(item, "ssh_ready"),
                service_ports=_service_ports(item),
            )
        )
    return containers
