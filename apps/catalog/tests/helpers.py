"""Test data helpers of the catalog app (plain helpers, no factory library)."""

from decimal import Decimal

from django.db.models import Q
from django.test import TestCase
from django.utils.text import slugify

from apps.catalog.models import Template
from apps.catalog.services import templates


def make_template(
    name: str = "Nokia SR Linux",
    category: str = Template.Category.ROUTER,
    kind: str = Template.Kind.NOKIA_SRLINUX,
    default_image: str = "ghcr.io/nokia/srlinux:25.7.1",
    *,
    images: tuple[str, ...] = (),
    port_forwards: tuple[dict, ...] = ({"port": 22, "protocol": "tcp", "description": "SSH"},),
    env: tuple[dict, ...] = (),
    volumes: tuple[dict, ...] = (),
    **extra,
) -> Template:
    """Create a template and its children through ``save_template``.

    A shipped template (migration ``catalog.0004``) of the same name or slug is deleted first,
    so the test gets exactly the values it asks for.
    """
    drop_shipped(name)
    fields = {
        "vendor": "Nokia",
        "netmap_type": Template.NetmapType.ROUTER,
        "if_pattern": "e1-{n}",
        "if_max": 32,
        "cpu": Decimal(2),
        "memory_mb": 4096,
        "config_extraction": category != Template.Category.APP,
        **extra,
    }
    template = Template(
        name=name, category=category, kind=kind, default_image=default_image, **fields
    )
    return templates.save_template(
        template, images=images, port_forwards=port_forwards, env=env, volumes=volumes
    )


def drop_shipped(*names: str) -> None:
    """Delete the shipped templates named ``names``, or all of them when no name is given.

    For tests that create their own template under a shipped name, or need an empty catalog.
    """
    shipped = Template.objects.filter(nodes__isnull=True)
    if names:
        query = Q()
        for name in names:
            query |= Q(name=name) | Q(slug=slugify(name))
        shipped = shipped.filter(query)
    shipped.delete()


class EmptyCatalogTestCase(TestCase):
    """A ``TestCase`` that starts without the shipped templates (catalog ``0005``)."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Delete the shipped templates, inside the class transaction."""
        super().setUpTestData()
        drop_shipped()


def form_data(**overrides) -> dict:
    """POST data of a valid router template (the image must be in the library)."""
    data = {
        "name": "Nokia SR Linux",
        "vendor": "Nokia",
        "category": "router",
        "netmap_type": "router",
        "kind": "nokia_srlinux",
        "default_image": "ghcr.io/nokia/srlinux:25.7.1",
        "if_pattern": "e1-{n}",
        "if_max": "32",
        "cpu": "2",
        "memory_gb": "4",
        "startup_config": "",
        "credentials_hint": "admin / NokiaSrl1!",
        "config_extraction": "on",
        "fwd_port": ["22"],
        "fwd_protocol": ["tcp"],
        "fwd_description": ["SSH"],
    }
    data.update(overrides)
    return data
