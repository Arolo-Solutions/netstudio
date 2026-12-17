"""Image references of a registry pull.

A pull names a declared registry, a repository path in it and a tag. Three spellings derive
from them:

- the path in the registry API (``library/nginx`` for a Docker Hub official image);
- the source given to skopeo (``docker.io/library/nginx:1.29-alpine``);
- ``Image.repository`` and ``Image.reference``: Docker Hub images short (``nginx``,
  ``grafana/grafana``), others with their registry (``ghcr.io/nokia/srlinux``), as ``docker
  load`` shows them on a host.

The administrator may also type a full reference in the repository field
(``ghcr.io/nokia/srlinux:25.7.1``): ``split_reference`` reads its registry host and tag.
"""

import re
from dataclasses import dataclass

from apps.catalog.models import DOCKER_HUB_HOSTS, Image, Registry

#: How skopeo and ``docker load`` name Docker Hub.
DOCKER_HUB_NAME = "docker.io"

# Docker distribution grammar (reference/regexp.go), lower case path components.
_COMPONENT = r"[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*"
PATH_RE = re.compile(rf"^{_COMPONENT}(?:/{_COMPONENT})*\Z")
TAG_RE = re.compile(r"^[\w][\w.-]{0,127}\Z")


class InvalidReference(ValueError):
    """A typed reference NetStudio cannot pull; ``field`` is the dialog field it concerns."""

    def __init__(self, message: str, field: str = "repository") -> None:
        """Keep the message and the field (``repository`` or ``tag``)."""
        super().__init__(message)
        self.field = field


def is_docker_hub(registry: Registry) -> bool:
    """True when ``registry`` is Docker Hub."""
    return registry.is_docker_hub


def split_reference(text: str) -> tuple[str, str, str]:
    """Split a typed reference into ``(host, path, tag)``; host and tag may be empty.

    The first component is a registry host when it has a dot or a port, or is ``localhost``
    (the rule of ``docker pull``). Digest references (``@sha256:...``) are refused: a pull
    stores a tag.
    """
    text = text.strip()
    if "@" in text:
        raise InvalidReference("Use a tag, not a digest (@sha256:...).")
    host = ""
    first, sep, rest = text.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        host, text = first.lower(), rest
    tag = ""
    name, colon, maybe_tag = text.rpartition(":")
    if colon and "/" not in maybe_tag:
        text, tag = name, maybe_tag
    return host, text.strip("/"), tag


def find_registry(host: str) -> Registry | None:
    """Return the declared registry of ``host`` (any Docker Hub spelling for Docker Hub)."""
    if host in DOCKER_HUB_HOSTS:
        return Registry.objects.filter(url__in=DOCKER_HUB_HOSTS).first()
    return Registry.objects.filter(url=host).first()


@dataclass(frozen=True)
class PullTarget:
    """What to pull: a declared registry, a repository path in it, a tag."""

    registry: Registry
    path: str
    tag: str

    @classmethod
    def build(cls, registry: Registry, repository: str, tag: str) -> PullTarget:
        """Normalise a repository typed for ``registry`` (``nginx`` on Docker Hub is
        ``library/nginx``) and check the path and the tag grammar."""
        path = repository.strip().strip("/").lower()
        if not PATH_RE.match(path):
            raise InvalidReference("Not a repository name: lower case letters, digits, . _ - /.")
        if is_docker_hub(registry) and "/" not in path:
            path = f"library/{path}"
        tag = tag.strip()
        if not TAG_RE.match(tag):
            raise InvalidReference(
                "Not a tag: letters, digits, . _ -, at most 128 characters.", field="tag"
            )
        return cls(registry, path, tag)

    @classmethod
    def from_image(cls, image: Image) -> PullTarget:
        """The target that ``image`` was created for (``image.registry`` must be set)."""
        registry = image.registry
        repository = image.repository
        if not is_docker_hub(registry):
            repository = repository.removeprefix(f"{registry.url}/")
        return cls.build(registry, repository, image.tag)

    @property
    def host(self) -> str:
        """Registry host as skopeo and the auth file name it."""
        return DOCKER_HUB_NAME if is_docker_hub(self.registry) else self.registry.url

    @property
    def source(self) -> str:
        """Full source reference: ``docker.io/library/nginx:1.29-alpine``."""
        return f"{self.host}/{self.path}:{self.tag}"

    @property
    def image_repository(self) -> str:
        """``Image.repository``: Docker Hub short, others with their registry."""
        if is_docker_hub(self.registry):
            return self.path.removeprefix("library/")
        return f"{self.registry.url}/{self.path}"

    @property
    def reference(self) -> str:
        """``Image.reference`` (``repository:tag``), also the tag ``docker load`` gives."""
        return f"{self.image_repository}:{self.tag}"


def pull_target(reference: str) -> PullTarget | None:
    """The target of an image reference that names a declared registry (``host/path:tag``), or
    None: a reference without a host, a host nobody declared, or a reference that is not valid.

    A reference without a host is looked for in the registries by ``resolve.resolve_pull_target``.
    """
    try:
        host, path, tag = split_reference(reference)
    except InvalidReference:
        return None
    registry = find_registry(host) if host and path else None
    if registry is None or registry.last_test_ok is False:
        return None
    try:
        return PullTarget.build(registry, path, tag or "latest")
    except InvalidReference:
        return None
