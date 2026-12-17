"""Role assignment: a user has exactly one role group."""

import logging

from django.contrib.auth.models import Group
from django.db import transaction

from apps.accounts.models import User
from apps.accounts.roles import Role

logger = logging.getLogger(__name__)


def set_role(user: User, role: Role | str) -> None:
    """Give ``user`` the role ``role`` and remove every other role group.

    Raises ``ValueError`` for an unknown role. Groups that are not role groups are kept.
    """
    if role not in Role.values:
        raise ValueError(f"Unknown role: {role!r}")
    with transaction.atomic():
        role_groups = Group.objects.filter(name__in=Role.values)
        target = role_groups.get(name=role)
        user.groups.remove(*role_groups.exclude(pk=target.pk))
        user.groups.add(target)
    logger.info("Role of user %s set to %s", user.pk, role)


def get_role(user: User) -> Role | None:
    """Return the role of ``user``, or ``None`` when it has no role group."""
    name = user.groups.filter(name__in=Role.values).values_list("name", flat=True).first()
    return Role(name) if name else None
