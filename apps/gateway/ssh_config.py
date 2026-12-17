"""OpenSSH client configuration of the labs.

SSH and NETCONF carry no name the gateway could route on, so NetStudio writes a client file
instead: one ``Host`` block per SSH (node port 22) or NETCONF (830) forward, from the gateway
label of the node (no domain: ``atlantic-pe1-9``) to the lab host and the forward's host port.
Nothing runs on the server. Pure functions: the service (``services/ssh.py``) gives the forwards.
"""

import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass

from apps.gateway.routes import gateway_label, is_dns_name

#: Node ports that get a block, with the suffix of their name.
SSH_PORT, NETCONF_PORT = 22, 830
SUFFIXES = {SSH_PORT: "", NETCONF_PORT: "-netconf"}
PORTS = tuple(SUFFIXES)

#: Options of every block: a redeploy gives the nodes new host keys.
OPTIONS = (
    "StrictHostKeyChecking no",
    "UserKnownHostsFile /dev/null",
    "LogLevel ERROR",
)

#: A login that may go on a ``User`` line: no space, quote or line break that would add options.
_USER = re.compile(r"\A[A-Za-z0-9._@+-]{1,64}\Z")

#: The line users add once to ``~/.ssh/config``.
INCLUDE_LINE = "Include ~/.ssh/netstudio/*.conf"


@dataclass(frozen=True)
class Forward:
    """What a block needs from one forward."""

    node_name: str
    lab_id: int
    node_port: int
    host_address: str
    host_port: int
    user: str = ""
    # The forward's primary key, to show its alias next to it (Access tab); 0 when unknown.
    key: int = 0


@dataclass(frozen=True)
class Block:
    """One ``Host`` block, or a forward left out (``alias`` empty, ``reason`` set)."""

    alias: str
    forward: Forward
    reason: str = ""


def host_name(address: str) -> str:
    """Return ``address`` for a ``HostName`` line: a plain IP or a DNS name, lower case.

    Raises ``ValueError`` for anything else (a scope id, a space, a line break): the value goes
    into the file, where it could add options.
    """
    if "%" not in address:
        try:
            return str(ipaddress.ip_address(address))
        except ValueError:
            pass
    name = address.lower().rstrip(".")
    if not is_dns_name(name):
        raise ValueError(f"Host address {address!r} is not an IP address or a DNS name.")
    return name


def assign_aliases(forwards: Iterable[Forward]) -> list[Block]:
    """Return a block per forward, in alias order; a forward whose names are all taken, or
    whose host address is not safe, comes back with a reason instead of an alias.

    Port 22 is ``<node>-<lab>``, port 830 ``<node>-<lab>-netconf``. Names can meet (nodes
    ``R1`` and ``r1``): the later forward takes ``<node>-<port>-<lab>`` (the gateway pattern of
    a second port), else no block. Forwards are taken in (lab, node name, node port) order, so
    the same forwards always give the same names.
    """
    ordered = sorted(forwards, key=lambda f: (f.lab_id, f.node_name, f.node_port, f.host_port))
    taken: set[str] = set()
    blocks: list[Block] = []
    for forward in ordered:
        try:
            host_name(forward.host_address)
        except ValueError:
            blocks.append(Block("", forward, "the lab host address is not a plain name"))
            continue
        suffix = SUFFIXES.get(forward.node_port, "")
        candidates = (
            gateway_label(forward.node_name, forward.lab_id) + suffix,
            gateway_label(forward.node_name, forward.lab_id, port=forward.node_port),
        )
        alias = next((name for name in candidates if name not in taken), "")
        if alias:
            taken.add(alias)
            blocks.append(Block(alias, forward))
        else:
            blocks.append(Block("", forward, "its name is used by another node"))
    return sorted(blocks, key=lambda block: (block.alias == "", block.alias))


def ssh_command(alias: str, node_port: int) -> str:
    """Return the command that uses ``alias``: NETCONF asks for its subsystem."""
    return f"ssh {alias} -s netconf" if node_port == NETCONF_PORT else f"ssh {alias}"


def _block(block: Block) -> list[str]:
    """Return the lines of one ``Host`` block."""
    forward = block.forward
    lines = [
        f"Host {block.alias}",
        f"    HostName {host_name(forward.host_address)}",
        f"    Port {forward.host_port}",
    ]
    if forward.user and _USER.match(forward.user):
        lines.append(f"    User {forward.user}")
    lines.extend(f"    {option}" for option in OPTIONS)
    return lines


def render_ssh_config(forwards: Iterable[Forward], header: str) -> str:
    """Return the client file: ``header`` as comments, then the blocks in alias order, then a
    comment per forward left out."""
    lines = [f"# {line}" if line else "#" for line in header.splitlines()]
    lines.append(f"# Once, at the top of ~/.ssh/config: {INCLUDE_LINE}")
    blocks = assign_aliases(forwards)
    for block in blocks:
        if block.alias:
            lines.append("")
            lines.extend(_block(block))
    left_out = [block for block in blocks if not block.alias]
    if left_out:
        lines.append("")
    for block in left_out:
        forward = block.forward
        name = re.sub(r"[^A-Za-z0-9._-]", "?", forward.node_name)
        lines.append(
            f"# Left out: {name} port {forward.node_port} of lab {forward.lab_id}: {block.reason}."
        )
    return "\n".join(lines) + "\n"


#: One-time setup on the user's computer: the folder, and the Include line put first in
#: ~/.ssh/config (ssh takes the first value it reads), once.
SETUP_COMMAND = (
    "mkdir -p ~/.ssh/netstudio && touch ~/.ssh/config && chmod 600 ~/.ssh/config && "
    f"(grep -qxF '{INCLUDE_LINE}' ~/.ssh/config || "
    f"{{ printf '%s\\n\\n' '{INCLUDE_LINE}' | cat - ~/.ssh/config > ~/.ssh/config.new && "
    "mv ~/.ssh/config.new ~/.ssh/config && chmod 600 ~/.ssh/config; })"
)


def install_command(text: str, file_name: str) -> str:
    """Return the shell command that writes ``text`` to ``~/.ssh/netstudio/<file_name>``.

    A quoted here-document: the shell expands nothing in it. ``render_ssh_config`` never writes
    a line equal to the end marker.
    """
    return f"cat > ~/.ssh/netstudio/{file_name} <<'NETSTUDIO_EOF'\n{text}NETSTUDIO_EOF"
