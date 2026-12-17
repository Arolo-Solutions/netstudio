"""What the studio shows next to a validation: the ``summary``.

The validation answer of the studio (``POST validate``, the save, the page's first one) carries
it so that the browser only displays: the issue counts and what they mean for a start (the
verdict), the nodes per category and the links, the memory estimate against the free memory
of the host, the port forward rules waiting for the next deployment, and, for the studio only,
the images each node can take (``image_choices``, keyed by ``node:<payload id>``): the REST API
and the MCP tools do not get that list (it grows with each node).
"""

from apps.catalog.models import Template
from apps.labs.models import Lab
from apps.labs.services.topology.images import image_choices, library_references
from apps.labs.services.topology.payload import Topology, target
from apps.labs.services.topology.validation import START_BLOCKING_WARNINGS, ValidationResult

_MB = 1024**2


def can_start(lab: Lab, can_write: bool) -> bool:
    """True when a user with ``can_write`` can start ``lab`` now (draft, stopped or failed)."""
    return can_write and Lab.can_transition(lab.state, Lab.State.DEPLOYING)


def summary(
    lab: Lab, topology: Topology, result: ValidationResult, *, startable: bool, images: bool = False
) -> dict:
    """Return the summary of ``result``, the validation of ``topology`` for ``lab``.

    ``startable``: the reader can start the lab now (``can_start``), which the verdict words.
    ``images``: add ``image_choices`` (the studio's answers only).
    """
    errors = len(result.errors)
    warnings = len(result.warnings)
    blocking = sum(1 for issue in result.warnings if issue.code in START_BLOCKING_WARNINGS)
    answer = {
        "errors": errors,
        "warnings": warnings,
        "blocking": blocking,
        "verdict": verdict(errors, warnings, blocking, startable),
        "counts": counts(topology),
        "memory": memory(lab, topology),
        "pending_forwards": lab.pending_forward_changes,
    }
    if images:
        answer["image_choices"] = node_images(topology)
    return answer


def _plural(count: int, word: str) -> str:
    """Return ``1 error``, ``2 errors``."""
    return f"{count} {word}{'' if count == 1 else 's'}"


def verdict(errors: int, warnings: int, blocking: int, startable: bool) -> dict:
    """What the validation box says about a start: ``{kind, check, title, text}``.

    ``kind`` is the callout colour, ``check`` names the case. ``blocking`` counts the warnings
    that can make the start refuse the lab: never "can be started" next to such a warning.
    Without ``startable`` (read access, or a lab that cannot start now) nothing is promised.
    """
    if errors:
        return {
            "kind": "danger",
            "check": "errors",
            "title": f"{_plural(errors, 'error')} to fix before starting"
            if startable
            else _plural(errors, "error"),
            "text": "The lab can be saved with errors, not started. Click an issue to select"
            " its element."
            if startable
            else "Click an issue to select its element.",
        }
    if blocking:
        which = "A warning below says" if blocking == 1 else f"{blocking} warnings below say"
        return {
            "kind": "warning",
            "check": "blocking",
            "title": "The start can be refused" if startable else "No error",
            "text": f"{which} when the start is refused. Click an issue to select its element.",
        }
    if warnings:
        return {
            "kind": "warning",
            "check": "warnings",
            "title": "The lab can be started" if startable else "No error",
            "text": "The warnings do not block the start."
            if startable
            else "The warnings do not block a start.",
        }
    return {
        "kind": "success",
        "check": "valid",
        "title": "The topology is valid",
        "text": "The lab can be started." if startable else "No error, no warning.",
    }


def counts(topology: Topology) -> dict:
    """Return the nodes per category (router, firewall, app) and the links of ``topology``."""
    categories = dict(
        Template.objects.filter(slug__in={node.template for node in topology.nodes}).values_list(
            "slug", "category"
        )
    )
    out = {category: 0 for category in Template.Category.values}
    for node in topology.nodes:
        category = categories.get(node.template)
        if category in out:
            out[category] += 1
    out["links"] = len(topology.links)
    return out


def node_images(topology: Topology) -> dict[str, list[str]]:
    """Return the images each node of ``topology`` can take (``images.image_choices``), keyed by
    its target (``node:41``, ``node:new-3``): the choices of its Image field."""
    templates = {
        template.slug: template
        for template in Template.objects.filter(
            slug__in={node.template for node in topology.nodes}
        ).prefetch_related("images")
    }
    library = library_references()
    return {
        target("node", node.id): image_choices(
            node.image_reference, templates.get(node.template), library
        )
        for node in topology.nodes
    }


def memory(lab: Lab, topology: Topology) -> dict:
    """Return the memory of all the nodes against the free memory of the host, in MB.

    ``percent`` is the estimate in percent of the free memory (at most 100), None while the
    host has not reported its free memory.
    """
    estimate = sum(node.memory_mb or 0 for node in topology.nodes)
    free_bytes = lab.host.host_facts.memory_free_bytes
    free = int(free_bytes) // _MB if free_bytes is not None else None
    percent = min(100, round(estimate / free * 100)) if free else None
    return {"estimate_mb": estimate, "free_mb": free, "percent": percent}
