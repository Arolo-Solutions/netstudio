"""Non-ASCII characters in a configuration applied over a serial console.

The vrnetlab launch script of a VM-based kind (``TYPED_KINDS``: FortiGate, PAN-OS, N9Kv,
C8000V, OcNOS) types the startup configuration line by line on the serial console of the virtual
machine (scrapli). RouterOS, VM-based too, gets its file over FTP, and a generic VM reads none:
no console, no warning. A non-ASCII character (an em dash in a comment) can make it wait forever
for the prompt: the node never ends its boot. NetStudio warns about such a version wherever it
comes in (upload, Import, Manage, Git pull), on its row of the Configurations tab and in the
start and restart dialogs, and offers to save an ASCII copy. Nothing is rewritten without the
user.
"""

import unicodedata

from apps.catalog.models import Template
from apps.labs.models import Lab, NodeConfig
from apps.labs.services.apply_now import VM_KINDS
from apps.labs.services.configs import AddResult, ConfigRefused, add_version, boot_config

#: VM-based kinds whose startup configuration vrnetlab types on the serial console.
TYPED_KINDS = VM_KINDS - {Template.Kind.MIKROTIK_ROS, Template.Kind.GENERIC_VM}
#: Longest part of the offending line quoted in a warning.
MAX_QUOTED = 60

#: Characters NFKD does not turn into ASCII, and what the ASCII copy writes instead.
ASCII_MAP = {
    "—": "-",  # em dash
    "–": "-",  # en dash
    "‒": "-",
    "‐": "-",
    "‑": "-",
    "−": "-",  # minus sign
    "‘": "'",
    "’": "'",
    "‚": "'",
    "′": "'",
    "“": '"',
    "”": '"',
    "„": '"',
    "″": '"',
    "«": '"',
    "»": '"',
    "‹": "'",
    "›": "'",
    "…": "...",
    "•": "*",
    "·": ".",
    " ": " ",  # no-break space (NFKD keeps it as a space too)
    " ": " ",
    "×": "x",
    "°": " deg",
    "€": "EUR",
    "©": "(c)",
    "®": "(R)",
    "™": "(TM)",
    "ß": "ss",
    "æ": "ae",
    "Æ": "AE",
    "œ": "oe",
    "Œ": "OE",
    "ø": "o",
    "Ø": "O",
    "ł": "l",
    "Ł": "L",
    "→": "->",
    "←": "<-",
    "﻿": "",  # byte order mark
}
#: What the ASCII copy writes for a character it cannot transliterate. Not ``?``: on a Cisco
#: console it asks for help instead of being typed.
UNKNOWN_CHAR = "_"


def first_non_ascii(text: str) -> tuple[int, str] | None:
    """Return ``(line number, line)`` of the first line of ``text`` with a non-ASCII character.

    The line is stripped and cut to ``MAX_QUOTED`` characters around the first such character.
    None when ``text`` is ASCII only.
    """
    if text.isascii():
        return None
    for number, line in enumerate(text.splitlines(), start=1):
        if line.isascii():
            continue
        line = line.strip()
        if len(line) > MAX_QUOTED:
            first = next(i for i, char in enumerate(line) if not char.isascii())
            start = max(0, min(first - MAX_QUOTED // 2, len(line) - MAX_QUOTED))
            line = ("…" if start else "") + line[start : start + MAX_QUOTED] + "…"
        return number, line
    return None


def console_warning(kind: str, text: str, subject: str = "This configuration") -> str:
    """Return the warning for ``text`` as the startup configuration of a ``kind`` node, or "".

    Only a kind whose configuration is typed on the console (``TYPED_KINDS``) warns: the
    others read their file.
    """
    if kind not in TYPED_KINDS:
        return ""
    found = first_non_ascii(text)
    if found is None:
        return ""
    number, line = found
    return (
        f"{subject} contains non-ASCII characters (line {number}: {line}): vrnetlab applies it"
        " over the serial console, which can hang the boot. Replace them (for example — with -)."
    )


def config_warning(config: NodeConfig, subject: str = "") -> str:
    """Return the console warning of the saved version ``config`` (text only), or ""."""
    if config.file:
        return ""
    subject = subject or f"{config.node.name} v{config.version}"
    return console_warning(config.node.template.kind, config.content, subject)


def boot_warnings(lab: Lab) -> list[str]:
    """Return the console warnings of what each router and firewall of ``lab`` boots with.

    The start dialog lists them: the saved version of the startup choice, else the
    template default. A node with ``suppress-startup-config`` boots with none.
    """
    warnings = []
    nodes = lab.nodes.with_configs().select_related("template", "startup_version")
    for node in nodes.order_by("name"):
        if node.suppress_startup_config or node.template.kind not in TYPED_KINDS:
            continue
        config = boot_config(node)
        if config is not None:
            config.node = node
            warning = config_warning(config)
        else:
            subject = f"The template default of {node.name}"
            warning = console_warning(node.template.kind, node.template.startup_config, subject)
        if warning:
            warnings.append(warning)
    return warnings


def ascii_title(config: NodeConfig) -> str:
    """Return the short form of the warning of ``config``, for a list of notes (Import, Manage)."""
    found = first_non_ascii(config.content) if not config.file else None
    line = f" (line {found[0]})" if found else ""
    return (
        f"{config.node.name} v{config.version} has non-ASCII characters{line}, which can hang"
        " its boot over the vrnetlab console: save an ASCII copy in the Configurations tab"
    )


def ascii_text(text: str) -> str:
    """Return ``text`` with every non-ASCII character transliterated (the ASCII copy).

    ``ASCII_MAP`` first (dashes, quotes, guillemets...), then NFKD without the combining marks
    (``é`` gives ``e``, ``ç`` gives ``c``); what is left becomes ``UNKNOWN_CHAR``.
    """
    if text.isascii():
        return text
    out = []
    for char in text:
        if char.isascii():
            out.append(char)
        elif char in ASCII_MAP:
            out.append(ASCII_MAP[char])
        else:
            decomposed = "".join(
                part
                for part in unicodedata.normalize("NFKD", char)
                if not unicodedata.combining(part)
            )
            out.append(decomposed if decomposed and decomposed.isascii() else UNKNOWN_CHAR)
    return "".join(out)


def save_ascii_copy(config: NodeConfig, user) -> AddResult:
    """Save the ASCII copy of ``config`` as a new version, comment ``ASCII copy of vN``.

    Origin "Uploaded": the user asked for it. Raises ``ConfigRefused`` for a multi-file version
    or one that is ASCII only already.
    """
    label = f"{config.node.name} v{config.version}"
    if config.file:
        raise ConfigRefused(f"{label} is a multi-file configuration: no ASCII copy.")
    if config.content.isascii():
        raise ConfigRefused(f"{label} has only ASCII characters already.")
    return add_version(
        config.node,
        ascii_text(config.content).encode(),
        NodeConfig.Origin.UPLOAD,
        user,
        comment=f"ASCII copy of v{config.version}",
    )
