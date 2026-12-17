"""Effective access of a user on a lab.

- Administrators (and superusers) have admin access on every lab.
- The owner has admin access.
- Otherwise the highest of the user's own share, the shares of their teams and the Everyone
  access of the lab (``Lab.everyone_access``).
- Admin is write plus deleting the lab and managing its shares.
- Viewers only read, even as owner or through a read-write or admin share: the role wins.
- A user without a role has no access (an account waiting for an administrator).
"""

from django.db import models

from apps.accounts.roles import Role
from apps.accounts.services import get_role
from apps.core.errors import Forbidden, NotFound
from apps.labs.models.lab_share import LabShare

#: Access of a user on a lab, from the lowest to the highest: the levels of a share.
Access = LabShare.Access

#: Share levels that give write access.
WRITE_LEVELS = (Access.WRITE, Access.ADMIN)

#: Order of the access levels, to compare them.
_RANK = {None: 0, Access.READ: 1, Access.WRITE: 2, Access.ADMIN: 3}


def role_of(user) -> Role | None:
    """Return the role of a signed-in ``user``; a superuser counts as an administrator."""
    if not user.is_authenticated:
        return None
    if user.is_superuser:
        return Role.ADMINISTRATOR
    return get_role(user)


def is_administrator(user) -> bool:
    """True for an administrator or a superuser."""
    return role_of(user) == Role.ADMINISTRATOR


def effective_access(user, lab) -> Access | None:
    """Return the access of ``user`` on ``lab``: admin, write, read or None."""
    role = role_of(user)
    if role is None:
        return None
    if role == Role.ADMINISTRATOR:
        return Access.ADMIN
    if lab.owner_id == user.pk:
        access = Access.ADMIN
    else:
        levels = list(
            lab.shares.filter(
                models.Q(user=user) | models.Q(team__memberships__user=user)
            ).values_list("access", flat=True)
        )
        if lab.everyone_access:
            levels.append(lab.everyone_access)
        access = max((Access(level) for level in levels), key=_RANK.get, default=None)
    if role == Role.VIEWER and access is not None:
        return Access.READ
    return access


def satisfies(access: Access | str | None, needed: Access | str) -> bool:
    """True when ``access`` is at least ``needed`` (admin satisfies write, write read)."""
    return _RANK[Access(access) if access else None] >= _RANK[Access(needed)]


def has_access(user, lab, needed: Access | str) -> bool:
    """True when the access of ``user`` on ``lab`` is at least ``needed``."""
    return satisfies(effective_access(user, lab), needed)


def writable_lab_ids(user, labs) -> set[int]:
    """Return the ids of the labs of ``labs`` on which ``user`` has write access.

    The same rules as ``effective_access``, in two queries for a whole list (lab list quick
    actions).
    """
    role = role_of(user)
    if role is None or role == Role.VIEWER:
        return set()
    ids = set(labs.values_list("pk", flat=True))
    if role == Role.ADMINISTRATOR:
        return ids
    from apps.labs.models import Lab

    writable = Lab.objects.filter(pk__in=ids).filter(
        models.Q(owner=user)
        | models.Q(everyone_access__in=WRITE_LEVELS)
        | models.Q(shares__user=user, shares__access__in=WRITE_LEVELS)
        | models.Q(shares__team__memberships__user=user, shares__access__in=WRITE_LEVELS)
    )
    return set(writable.values_list("pk", flat=True))


#: Roles that create labs (the lab list New and Import buttons).
CREATOR_ROLES = (Role.ADMINISTRATOR, Role.LAB_USER)


def require_creator(user) -> None:
    """Refuse a role that cannot create labs: viewers (403 ``role_not_allowed``)."""
    if role_of(user) not in CREATOR_ROLES:
        raise Forbidden("Your role cannot create labs.", code="role_not_allowed")


def lab_for(user, lab_id, needed: Access | str = Access.READ):
    """Return lab ``lab_id`` when ``user`` has ``needed`` access on it.

    The one place that decides, for the UI, the REST API and the MCP tools:

    - no access, no such lab, or an id that is not a number: ``NotFound`` (a lab is not
      revealed);
    - too low an access: ``Forbidden`` with the cause as its ``code``: ``viewer_read_only``
      (the role wins over any share), ``lab_admin_only`` (write is not enough) or
      ``lab_read_only`` (a read-only share).

    The lab carries ``api_access``, the effective access of ``user``.
    """
    # Imported here: the models load before the services.
    from apps.labs.models import Lab

    try:
        pk = int(lab_id)
    except TypeError, ValueError:
        raise NotFound("No lab matches the given id.") from None
    lab = Lab.objects.select_related("host", "owner").filter(pk=pk).first()
    access = effective_access(user, lab) if lab is not None else None
    if access is None:
        raise NotFound("No lab matches the given id.")
    if not satisfies(access, needed):
        if role_of(user) == Role.VIEWER:
            raise Forbidden("The viewer role is read-only.", code="viewer_read_only")
        if satisfies(access, Access.WRITE):
            raise Forbidden(
                "Admin access on this lab is needed: ask its owner.", code="lab_admin_only"
            )
        raise Forbidden(
            "Read-only access on this lab: ask its owner for write access.", code="lab_read_only"
        )
    lab.api_access = access
    return lab


def node_of(lab, ref):
    """Return the node of ``lab`` named or numbered ``ref`` (404 otherwise)."""
    nodes = lab.nodes.select_related("template")
    node = None
    text = str(ref).strip() if ref is not None else ""
    if text.isdigit():
        node = nodes.filter(pk=int(text)).first()
    if node is None and text:
        node = nodes.filter(name=text).first()
    if node is None:
        raise NotFound(f"No node {text or '(none)'} in lab {lab.name}.")
    return node
