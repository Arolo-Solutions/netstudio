"""Run command on several nodes of a running lab (Nodes tab).

One ``node_exec`` operation with one ``node.exec`` job: the daemon runs the commands on each
node at the same time (at most 8 at once) and answers with the output of each
(``tests/contract/node-exec.json``). Routers and firewalls run them in their CLI over SSH,
signed in with the node login, as the web terminal does (``apps.terminals.services.sessions``);
apps in a shell of their container (docker exec).

The logins and the values to mask travel sealed (``payload_encrypted``). The operation holds
the lab while it runs, as an extraction does: a command may change the configuration of a node,
and a restart must not cut it halfway. It is listed in the activity; the outputs stay in the
result of the job, the dialog that ran it shows them (``outcome``).
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from django.db import transaction

from apps.core import crypto
from apps.labs.models import Lab, Node
from apps.labs.services.clab import CLAB_PREFIX
from apps.operations.models import Job, Operation
from apps.operations.services.deploy_files import SEALED_PAYLOAD
from apps.operations.services.labs import (
    RESTARTABLE,
    LabActionRefused,
    _check_host_online,
    _check_idle,
    _check_state,
    _check_write,
    _create,
    _lock,
    _node_options,
    _selection,
    deployed_name,
)
from apps.operations.services.reads import strip_ansi, values_to_mask
from apps.terminals.models import TerminalSession
from apps.terminals.services.sessions import (
    SSH_PORT,
    _known_host_key,
    method_of,
    node_login,
)

logger = logging.getLogger(__name__)

#: Bounds of a request (the daemon checks them too).
MAX_COMMANDS = 20
MAX_COMMAND_LENGTH = 500
MAX_NODES = 32
#: Seconds each node gets, connection included: the choices of the dialog.
TIMEOUT_CHOICES = (30, 60, 120, 300)
DEFAULT_TIMEOUT = 60

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass
class NodeOutput:
    """What one node answered: ``ok``, its output (escape sequences removed), the error."""

    node: str
    ok: bool
    output: str
    error: str
    seconds: float


def run_blocker(lab: Lab, node: Node) -> str:
    """Return why ``node`` cannot run a command now, or ``""``: it must run, and a router or a
    firewall needs the management network and a login (SSH from the host, as the Terminal)."""
    if node.runtime_state != Node.RuntimeState.RUNNING:
        return f"{node.name} is not running."
    if method_of(node) == TerminalSession.Method.SSH:
        if not node.mgmt_on:
            return f"{node.name} is not on the management network: the host cannot reach its SSH."
        if not node_login(node)[0]:
            return (
                f"No login is known for {node.name}: set the credentials of the node or of its"
                " template."
            )
    return ""


def clean_commands(text: str) -> list[str]:
    """Return the commands of ``text``, one per line, blank lines dropped; raise
    ``LabActionRefused`` when there is none, too many, one too long or a control character."""
    commands = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not commands:
        raise LabActionRefused("Type a command.")
    if len(commands) > MAX_COMMANDS:
        raise LabActionRefused(f"{MAX_COMMANDS} commands at most, one per line.")
    for command in commands:
        if len(command) > MAX_COMMAND_LENGTH:
            raise LabActionRefused(f"A command is {MAX_COMMAND_LENGTH} characters at most.")
        if _CONTROL.search(command):
            raise LabActionRefused("A command holds a control character.")
    return commands


def _target(lab: Lab, node: Node, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The entry of ``node`` in the payload: in clear, and its sealed form (the login)."""
    method = method_of(node)
    entry: dict[str, Any] = {
        "node": node.name,
        "method": method,
        "kind": node.template.kind,
        "container": f"{CLAB_PREFIX}-{name}-{node.name}",
        "container_id": node.container_id,
    }
    if method == TerminalSession.Method.SSH:
        username, password = node_login(node)
        entry.update(
            address=node.mgmt_ipv4 or "",
            port=SSH_PORT,
            username=username,
            known_host_key=_known_host_key(node),
        )
        return entry, {**entry, "password": password}
    return entry, entry


def run_command(lab: Lab, nodes, user, text: str, timeout: int = DEFAULT_TIMEOUT) -> Operation:
    """Run the commands of ``text`` (one per line) on ``nodes`` of a running or degraded lab."""
    _check_write(lab, user)
    chosen = _selection(lab, nodes)
    if len(chosen) > MAX_NODES:
        raise LabActionRefused(f"Select {MAX_NODES} nodes at most.")
    commands = clean_commands(text)
    if timeout not in TIMEOUT_CHOICES:
        raise LabActionRefused(f"Pick a time limit of {', '.join(map(str, TIMEOUT_CHOICES))} s.")
    what = "run a command"
    with transaction.atomic():
        _lock(lab)
        _check_state(lab, RESTARTABLE, what)
        _check_idle(lab)
        _check_host_online(lab.host, what)
        for node in chosen:
            node.refresh_from_db(
                fields=["runtime_state", "user_stopped", "mgmt_ipv4", "container_id"]
            )
            blocker = run_blocker(lab, node)
            if blocker:
                raise LabActionRefused(blocker)
        name = deployed_name(lab)
        public, private = zip(*(_target(lab, node, name) for node in chosen), strict=True)
        common = {"lab": name, "commands": commands, "timeout_seconds": timeout}
        payload = {
            **common,
            "nodes": list(public),
            SEALED_PAYLOAD: crypto.encrypt(
                json.dumps({"nodes": list(private), "mask": values_to_mask(lab)})
            ),
        }
        options = {**_node_options(chosen), "commands": commands, "timeout": timeout}
        operation = _create(
            Operation.Kind.NODE_EXEC, lab, user, [(Job.Type.NODE_EXEC, payload)], options
        )
        operation.append_log([f"$ {command}" for command in commands])
    logger.info("Lab %s: command on %s queued (operation %s)", lab.pk, len(chosen), operation.pk)
    return operation


def outputs(job: Job) -> list[NodeOutput]:
    """Return the answer of each node of a finished ``node.exec`` job, in the order asked."""
    items = (job.result or {}).get("nodes")
    if not isinstance(items, list):
        return []
    answers = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("node"), str):
            continue
        try:
            seconds = round(float(item.get("seconds") or 0), 1)
        except TypeError, ValueError:
            seconds = 0.0
        answers.append(
            NodeOutput(
                node=item["node"],
                ok=bool(item.get("ok")),
                output=strip_ansi(str(item.get("output") or "")),
                error=strip_ansi(str(item.get("error") or "")),
                seconds=seconds,
            )
        )
    return answers
