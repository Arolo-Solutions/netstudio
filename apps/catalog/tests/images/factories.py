"""Test data helpers of the images app (plain helpers, no factory library)."""

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services import set_role
from apps.catalog.models import Image, Registry


def make_user(username: str, role: Role | None = None) -> User:
    """Create a user with ``role`` (no role group when None)."""
    user = User.objects.create_user(username, password="pw")
    if role:
        set_role(user, role)
    return user


def make_registry(
    name: str = "Arolo registry",
    url: str = "registry.example.com",
    auth: str = Registry.Auth.ANONYMOUS,
    username: str = "",
    secret: str = "",
    **extra,
) -> Registry:
    """Create a registry, with its secret encrypted."""
    registry = Registry(name=name, url=url, auth=auth, username=username, **extra)
    registry.set_secret(secret)
    registry.save()
    return registry


def make_image(
    repository: str = "nginx",
    tag: str = "1.29-alpine",
    source: str = Image.Source.REGISTRY,
    status: str = Image.Status.READY,
    **extra,
) -> Image:
    """Create an image of the library."""
    defaults = {
        "image_id": "sha256:" + "a1" * 32,
        "size_bytes": 50 * 1024**2,
    }
    return Image.objects.create(
        repository=repository, tag=tag, source=source, status=status, **{**defaults, **extra}
    )
