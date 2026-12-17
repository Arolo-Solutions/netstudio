"""Test data helpers of the labs app (plain helpers, no factory library)."""

from decimal import Decimal

from apps.accounts.models import Team, TeamMembership, User
from apps.accounts.roles import Role
from apps.accounts.services import set_role
from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.hosts.models import Host
from apps.labs.models import Lab, Node

HTMX = {"HTTP_HX_REQUEST": "true"}


def make_user(username: str, role: Role | None = Role.LAB_USER) -> User:
    """Create a user with ``role`` (no role group when None)."""
    user = User.objects.create_user(username, password="pw")
    if role:
        set_role(user, role)
    return user


def make_team(name: str, *members: User) -> Team:
    """Create a team with ``members``."""
    team = Team.objects.create(name=name)
    for member in members:
        TeamMembership.objects.create(team=team, user=member)
    return team


def make_host(name: str = "lab-host-1", **fields) -> Host:
    """Create a host with the lab resources of the tests."""
    values = {
        "address": f"{name}.example.com",
        "port_range_start": 20000,
        "port_range_end": 29999,
        "mgmt_pool": "172.20.0.0/16",
    }
    values.update(fields)
    return Host.objects.create(name=name, **values)


def make_lab(owner: User, host: Host, name: str = "dc-fabric", **fields) -> Lab:
    """Create a draft lab."""
    return Lab.objects.create(name=name, owner=owner, host=host, **fields)


def make_app_template() -> Template:
    """Create the Grafana app template."""
    return make_template(
        "Grafana",
        category=Template.Category.APP,
        kind=Template.Kind.LINUX,
        default_image="grafana/grafana:12.1.0",
        vendor="Grafana",
        port_forwards=(),
        volumes=({"name": "data", "path": "/var/lib/grafana"},),
    )


def make_node(lab: Lab, template: Template, name: str = "spine1", **fields) -> Node:
    """Create a node of ``lab`` from ``template`` with the template defaults."""
    values = {
        "image_reference": template.default_image,
        "cpu": Decimal(template.cpu),
        "memory_mb": template.memory_mb,
    }
    values.update(fields)
    return Node.objects.create(lab=lab, template=template, name=name, **values)
