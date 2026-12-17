"""Find where an image the library lacks can be pulled from (a lab start pulls it).

A reference that names a host (``ghcr.io/nokia/srlinux:25.7.1``) belongs to that registry. A bare
name (``postgres:18-alpine``) is looked for in the declared registries, in the order of the Pull
dialog (the default one, Docker Hub, then by name): the first that has the repository and the
tag gives it, as the Pull button does.
"""

from dataclasses import dataclass, field

from apps.catalog.images.services import browse
from apps.catalog.images.services.reference import (
    InvalidReference,
    PullTarget,
    pull_target,
    split_reference,
)
from apps.catalog.models import Registry


def candidate_registries(reference: str) -> list[Registry]:
    """The registries that may give ``reference``, without asking them (the database only).

    The declared registry of its host, or, for a bare name, every registry whose last test did
    not fail. Empty: a host nobody declared, or a reference that is not valid.
    """
    try:
        host, path, _tag = split_reference(reference)
    except InvalidReference:
        return []
    if not path:
        return []
    if host:
        target = pull_target(reference)
        return [target.registry] if target is not None else []
    return list(Registry.objects.default_first().exclude(last_test_ok=False))


@dataclass
class Lookup:
    """What the registries answered for a reference.

    ``target``: where to pull it from, None when no registry has it. ``missing``: the registries
    that answered it is not there. ``unchecked``: ``(registry, reason)`` of those that could not
    be asked (down, credentials refused, rate limit): the answer for them is unknown.
    """

    target: PullTarget | None = None
    missing: list[str] = field(default_factory=list)
    unchecked: list[tuple[str, str]] = field(default_factory=list)


#: Answers of ``browse.list_tags`` that mean "this registry does not have it".
_NOT_THERE = ("No repository ", "This repository has no tag.")


def lookup(reference: str) -> Lookup:
    """Ask the candidate registries for ``reference`` (the tags of its repository, cached for a
    minute) and say where it can be pulled from.

    A reference that names a host is asked of that registry alone; a bare name of each candidate
    in turn, the first that lists the tag winning.
    """
    found = Lookup()
    try:
        _host, path, tag = split_reference(reference)
    except InvalidReference:
        return found
    tag = tag or "latest"
    for registry in candidate_registries(reference):
        try:
            target = PullTarget.build(registry, path, tag)
        except InvalidReference:
            continue
        answer = browse.list_tags(registry, target.path)
        if tag in answer.items:
            found.target = target
            return found
        if answer.items or answer.message.startswith(_NOT_THERE):
            found.missing.append(registry.name)
        else:
            found.unchecked.append((registry.name, answer.message))
    return found


def resolve_pull_target(reference: str) -> PullTarget | None:
    """The target to pull ``reference`` from, or None when no registry has it."""
    return lookup(reference).target
