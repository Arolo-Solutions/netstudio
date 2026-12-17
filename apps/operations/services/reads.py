"""Read-only requests of the instance panel.

- ``request_logs``: the last lines of the log of the container of a node (``container.logs``),
  at most 64 KB, the secrets of the lab masked by the daemon (the stack secrets, the account
  passwords and the values the provisioning kept, the logins of the nodes);
- ``request_listing`` and ``request_file``: the entries of a folder of a volume and one file of
  it (``volume.list``, ``volume.read``, at most 1 MB), the daemon keeping every path inside the
  volume.

Each is an operation of a kind that holds nothing and is not listed in the activity
(``READ_KINDS``) with one job; the page asks for the result until the job is over (``outcome``).
Write access to the lab is needed: a log or a file may hold what a user with read access must
not see. The values to mask travel sealed (``payload_encrypted``). A file read waits in the
result of its job until it is downloaded once, then it is wiped (``take_file``).
"""

import base64
import json
import re
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import PermissionDenied
from django.utils import timezone

from apps.core import crypto
from apps.hosts.models import Host
from apps.labs.models import Lab, Node, NodeVolume
from apps.labs.services.access import Access, has_access
from apps.operations.models import Job, Operation
from apps.operations.services.deploy_files import SEALED_PAYLOAD
from apps.operations.services.operations import create_operation

#: Longest path of a volume, and the lines a log read may ask for.
MAX_PATH = 500
LINE_CHOICES = (50, 200, 500, 1000)
#: A finished file read nobody downloaded is wiped after this long.
FILE_KEPT_SECONDS = 600
#: Lab states in which a container has a log to read.
LOG_STATES = (Lab.State.RUNNING, Lab.State.DEGRADED, Lab.State.PAUSED)


#: Terminal escape sequences a container log may hold: colours and cursor moves (CSI), titles and
#: links (OSC), and the lone two-character escapes. Removed before the log is shown.
_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI: ESC [ params final
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: ESC ] text BEL or ST
    r"|\x1b[@-~]"  # a lone escape such as ESC c
)


def strip_ansi(text: str) -> str:
    """Return ``text`` without terminal escape sequences (the colours of ``\x1b[32m[INFO]``)."""
    return _ANSI.sub("", text).replace("\x1b", "")


#: How a log line is told an error or a warning (Logs dialog): from its
#: text only, so it is a guess. systemd ``[FAILED]``; syslog ``%FACILITY-N-MNEMONIC`` with a
#: severity 0 to 3 (error) or 4 (warning), as Cisco and Arista write it; ``level=error`` and
#: ``"level":"error"`` (logfmt, JSON); ``ERROR``, ``FATAL``, ``CRITICAL``, ``panic:`` as a word.
_LOG_ERROR = re.compile(
    r"\[FAILED\]|%[A-Z0-9_-]+-[0-3]-[A-Z0-9_]+"
    r"|\blevel=\"?(?:error|fatal|crit(?:ical)?|panic)\b|\"level\"\s*:\s*\"(?:error|fatal|critical|panic)\""
    r"|\b(?:ERROR|FATAL|CRITICAL|PANIC)\b|\bpanic:",
)
_LOG_WARNING = re.compile(
    r"%[A-Z0-9_-]+-4-[A-Z0-9_]+|\blevel=\"?warn(?:ing)?\b|\"level\"\s*:\s*\"warn(?:ing)?\""
    r"|\bWARN(?:ING)?\b"
)
_LOG_OK = re.compile(r"^\s*\[\s+OK\s+\]")
#: A run of at least this many ``[  OK  ]`` lines is folded in the dialog.
LOG_FOLD_RUN = 8


def log_view(text: str) -> dict[str, Any]:
    """Return a container log as the Logs dialog shows it: its lines numbered, each with its
    level (``error``, ``warning``, ``ok`` or ``""``), long runs of ``[  OK  ]`` lines folded,
    and the count of errors and warnings.

    A console written for a terminal ends its lines with ``\\r\\n``, often ``\\r\\r\\n``: each is
    one line end here (the dialog showed an empty line after every line).
    """
    text = re.sub(r"\r+\n", "\n", strip_ansi(text)).replace("\r", "\n")
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    lines = []
    for number, row in enumerate(rows, start=1):
        if _LOG_ERROR.search(row):
            level = "error"
        elif _LOG_WARNING.search(row):
            level = "warning"
        elif _LOG_OK.search(row):
            level = "ok"
        else:
            level = ""
        lines.append({"n": number, "text": row, "level": level})
    blocks: list[dict[str, Any]] = []
    run: list[dict[str, Any]] = []

    def close_run() -> None:
        if len(run) >= LOG_FOLD_RUN:
            blocks.append({"fold": True, "lines": list(run)})
        else:
            blocks.extend({"fold": False, "lines": [line]} for line in run)
        run.clear()

    for line in lines:
        if line["level"] == "ok":
            run.append(line)
            continue
        close_run()
        blocks.append({"fold": False, "lines": [line]})
    close_run()
    return {
        "blocks": blocks,
        "lines": len(lines),
        "errors": sum(1 for line in lines if line["level"] == "error"),
        "warnings": sum(1 for line in lines if line["level"] == "warning"),
        "text": "\n".join(rows),
    }


class ReadRefused(Exception):
    """The request cannot be made now; the message says why, for the user."""


def check_access(lab: Lab, user) -> None:
    """Refuse a user without write access on ``lab``."""
    if user is None or not has_access(user, lab, Access.WRITE):
        raise PermissionDenied("Write access to the lab is needed.")


def check_host(lab: Lab) -> None:
    """Refuse when the daemon of the host of ``lab`` is not online."""
    host = Host.objects.get(pk=lab.host_id)
    if host.status != Host.Status.ONLINE:
        raise ReadRefused(f"Host {host.name} is {host.get_status_display().lower()}.")


def values_to_mask(lab: Lab) -> list[str]:
    """Return the secrets of ``lab`` a log must not show: stack secrets, kept values of every
    instance (account password, tokens, generated values), the logins of the nodes."""
    values: set[str] = set()
    for instance in lab.stacks.all():
        try:
            values.update(str(v) for v in instance.get_secrets().values())
            values.update(str(v) for v in instance.get_provision_state().values())
        except crypto.DecryptionError, ValueError:
            continue
    for node in lab.nodes.all():
        if node.credentials_password:
            values.add(node.credentials_password)
    return sorted(v for v in values if len(v) >= 4)


def _sealed(public: dict[str, Any], private: dict[str, Any]) -> dict[str, Any]:
    """The stored form of a payload: ``public`` in clear, ``private`` sealed."""
    return {**public, SEALED_PAYLOAD: crypto.encrypt(json.dumps(private))}


def _operation(lab: Lab, user, kind: str, job_type: str, payload: dict, options: dict) -> Operation:
    """Create the operation of a read request with its one job."""
    return create_operation(
        kind, host=lab.host, lab=lab, user=user, jobs=[(job_type, payload)], options=options
    )


def request_logs(lab: Lab, node: Node, user, lines: int = 200) -> Operation:
    """Ask the daemon for the last ``lines`` of the log of the container of ``node``."""
    check_access(lab, user)
    if node.lab_id != lab.pk:
        raise ReadRefused(f"{node.name} is not a node of {lab.name}.")
    if lines not in LINE_CHOICES:
        raise ReadRefused(f"Ask for {', '.join(map(str, LINE_CHOICES))} lines.")
    if lab.state not in LOG_STATES:
        raise ReadRefused(f"{lab.name} is {lab.get_state_display().lower()}: no container to read.")
    check_host(lab)
    from apps.operations.services.labs import deployed_name

    name = deployed_name(lab)
    payload = _sealed(
        {"lab": name, "node": node.name, "lines": lines},
        {"lab": name, "node": node.name, "lines": lines, "mask": values_to_mask(lab)},
    )
    return _operation(
        lab,
        user,
        Operation.Kind.CONTAINER_LOGS,
        Job.Type.CONTAINER_LOGS,
        payload,
        {"node": node.name, "lines": lines},
    )


def clean_path(path: str) -> str:
    """Return ``path`` as the daemon takes it, or raise ``ReadRefused``."""
    if not path.startswith("/") or "\0" in path or len(path) > MAX_PATH:
        raise ReadRefused("A path inside a volume starts with / and is at most 500 characters.")
    if ".." in path.split("/"):
        raise ReadRefused("A path inside a volume has no .. in it.")
    return path


def volume_of(lab: Lab, volume_id: int) -> NodeVolume:
    """Return the volume ``volume_id`` of ``lab`` that is on the host, or raise ``ReadRefused``."""
    volume = (
        NodeVolume.objects.select_related("node")
        .filter(pk=volume_id, node__lab=lab)
        .exclude(status=NodeVolume.Status.REMOVE_PENDING)
        .first()
    )
    if volume is None or volume.created_on_host_at is None:
        raise ReadRefused("This volume is not on the host: nothing to read.")
    return volume


def _volume_request(lab: Lab, volume_id: int, path: str, user, job_type: str) -> Operation:
    check_access(lab, user)
    volume = volume_of(lab, volume_id)
    path = clean_path(path)
    check_host(lab)
    payload: dict[str, Any] = {"volume": volume.docker_name, "path": path}
    options = {"volume": volume.docker_name, "path": path, "volume_id": volume.pk}
    return _operation(lab, user, Operation.Kind.VOLUME_BROWSE, job_type, payload, options)


def request_listing(lab: Lab, volume_id: int, path: str, user) -> Operation:
    """Ask the daemon for the entries of the folder ``path`` of a volume."""
    return _volume_request(lab, volume_id, path, user, Job.Type.VOLUME_LIST)


def request_file(lab: Lab, volume_id: int, path: str, user) -> Operation:
    """Ask the daemon for the file ``path`` of a volume (at most 1 MB)."""
    return _volume_request(lab, volume_id, path, user, Job.Type.VOLUME_READ)


@dataclass
class Outcome:
    """Where a read request stands: ``state`` is pending, done or failed."""

    state: str
    operation: Operation
    data: dict[str, Any]
    error: str = ""


def outcome(operation: Operation) -> Outcome:
    """Return the state of a read request and, when it is over, its result."""
    job = operation.jobs.first()
    if job is None or job.status in (Job.Status.QUEUED, Job.Status.CLAIMED, Job.Status.RUNNING):
        return Outcome("pending", operation, {})
    if job.status == Job.Status.SUCCEEDED:
        return Outcome("done", operation, job.result or {})
    return Outcome("failed", operation, {}, job.error or "The read failed.")


def request_of(lab: Lab, user, operation_id: int, kinds: tuple[str, ...]) -> Operation | None:
    """Return the read request ``operation_id`` of ``lab`` made by ``user``, or None."""
    return Operation.objects.filter(pk=operation_id, lab=lab, user=user, kind__in=kinds).first()


def take_file(operation: Operation) -> tuple[str, bytes] | None:
    """Return the name and bytes of a finished file read, once: the content is wiped from the
    result after this call. None when it is not over, failed, already taken or too old."""
    job = operation.jobs.filter(type=Job.Type.VOLUME_READ).first()
    if job is None or job.status != Job.Status.SUCCEEDED:
        return None
    content = (job.result or {}).get("content")
    age = (timezone.now() - (job.finished_at or job.created_at)).total_seconds()
    if not content or age > FILE_KEPT_SECONDS:
        wipe_file(job)
        return None
    data = base64.b64decode(content)
    wipe_file(job)
    return (job.result or {}).get("path", "file").rsplit("/", 1)[-1] or "file", data


def wipe_file(job: Job) -> None:
    """Drop the content of a file read from its result (kept: the path and the size)."""
    result = dict(job.result or {})
    if "content" in result:
        result["content"] = ""
        result["wiped"] = True
        job.result = result
        job.save(update_fields=["result", "updated_at"])
