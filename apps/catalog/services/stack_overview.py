"""What the Overview tab of the stack page shows: the stack read as a sheet, nothing to fill.

Each member with what a lab gets of it (image, resources, ports, volumes, how many variables,
the members and secrets it names, what it starts after), the totals, the address of the tool and
the provisioning steps folded into a few lines (``pack_groups``). Read only.
"""

import re
from typing import Any

from apps.catalog.models import Pack, Stack
from apps.catalog.services import pack_groups

_NAMED = re.compile(r"\$\{(node|secret):([^}]+)\}")


def _texts(member: dict) -> list[str]:
    """Every text of ``member`` a placeholder may sit in: variables, files, commands."""
    out = [str(value) for value in (member.get("env") or {}).values()]
    for item in member.get("files") or []:
        out.append(str(item.get("content", "")) if isinstance(item, dict) else str(item))
    out += [str(line) for line in member.get("exec") or []]
    out += [str(member.get("entrypoint") or ""), str(member.get("cmd") or "")]
    return out


def _health(member: dict) -> str:
    """The healthcheck of ``member`` in a few words, '' without one."""
    check = (member.get("advanced") or {}).get("healthcheck") or {}
    test = check.get("test")
    if not test:
        return ""
    words = [str(word) for word in test] if isinstance(test, list) else [str(test)]
    text = " ".join(word for word in words if word not in ("CMD", "CMD-SHELL"))
    return text if len(text) <= 60 else text[:57] + "..."


def _number(value: Any) -> float:
    """``value`` as a number, 0 when it is empty or not one."""
    try:
        return float(value)
    except TypeError, ValueError:
        return 0.0


def member_cards(stack: Stack) -> list[dict[str, Any]]:
    """One card per member of ``stack``, in the order of the definition."""
    cards = []
    for member in stack.members:
        names: dict[str, list[str]] = {"node": [], "secret": []}
        for text in _texts(member):
            for kind, name in _NAMED.findall(text):
                if name not in names[kind]:
                    names[kind].append(name)
        cards.append(
            {
                "key": member["key"],
                "web": member["key"] == stack.web,
                "image": member.get("image") or "",
                "template": member.get("template") or "",
                "icon": member.get("icon") or "",
                "cpu": member.get("cpu") or "",
                "memory_mb": member.get("memory_mb") or "",
                "forwards": member.get("forwards") or [],
                "volumes": member.get("volumes") or [],
                "env_count": len(member.get("env") or {}),
                "file_count": len(member.get("files") or []),
                "nodes": names["node"],
                "secrets": names["secret"],
                "wait_for": member.get("wait_for") or [],
                "health": _health(member),
            }
        )
    return cards


def connection(stack: Stack | None, has_error: bool = False) -> dict[str, Any]:
    """The connection to the tool as the Provisioning tab sums it up in one line, from the
    saved stack (``stack`` None: a new one): ``url``, ``auth``, ``insecure``, ``settings`` (the
    number of instance settings), ``open`` (the fields shown unfolded: a new stack, no saved
    address, or ``has_error`` in them) and ``pack_count`` (the packs with a section for it, the
    filter of the Packs page)."""
    api = (stack.api if stack else None) or {}
    url = str(api.get("url") or "")
    return {
        "url": url,
        "auth": str(api.get("auth") or ""),
        "insecure": bool(api.get("insecure_tls")),
        "settings": len(stack.instance_settings or []) if stack else 0,
        "open": stack is None or not url or has_error,
        "pack_count": Pack.objects.filter(for_stacks=stack).count() if stack else 0,
    }


def context(stack: Stack) -> dict[str, Any]:
    """The Overview of ``stack``: ``members`` (cards), the totals, the web member and its first
    port (``tool``), and the lines of its provisioning steps (``steps``)."""
    cards = member_cards(stack)
    web = next((card for card in cards if card["web"]), None)
    cpu = sum(_number(card["cpu"]) for card in cards)
    memory = sum(_number(card["memory_mb"]) for card in cards)
    steps = stack.steps if isinstance(stack.steps, list) else []
    return {
        "members": cards,
        "cpu": f"{cpu:g}" if cpu else "",
        "memory_gb": f"{memory / 1024:g}" if memory else "",
        "tool": {"member": web["key"], "forward": (web["forwards"] or [None])[0]} if web else None,
        "steps": pack_groups.entries(stack.slug or "stack", steps, {}),
        "step_count": len(steps),
    }
