"""The rail menu of the shell.

Each entry names its URL by route name. A route that does not exist yet (its app comes in a
later task) renders as a disabled entry instead of failing the page. An entry with ``roles``
shows only to users that hold one of them (the admin pages are for administrators); a
group left without entries is not shown. The Labs entry carries the number of labs the user
can read.
"""

from dataclasses import dataclass
from functools import cache

from django.http import HttpRequest
from django.urls import NoReverseMatch, reverse

from apps.accounts.roles import Role
from apps.core.mixins import user_has_role
from apps.labs.models import Lab


@dataclass(frozen=True)
class MenuItem:
    """One link of the rail."""

    key: str
    label: str
    icon: str
    url_name: str
    # Namespaces or route names (``namespace:name``) that make the entry active.
    active_on: tuple[str, ...] = ()
    # Roles that see the entry; empty means every signed-in user.
    roles: tuple[Role, ...] = ()


@dataclass(frozen=True)
class MenuGroup:
    """A titled group of links (``title`` is empty for the first, untitled group)."""

    title: str
    items: tuple[MenuItem, ...]


ADMIN = (Role.ADMINISTRATOR,)

#: Routes of the Teams and users page (the accounts app also holds sign-in and sign-out).
TEAM_ROUTES = (
    "accounts:teams",
    "accounts:team_new",
    "accounts:team_edit",
    "accounts:team_delete",
    "accounts:user_role",
)

MENU: tuple[MenuGroup, ...] = (
    MenuGroup("", (MenuItem("labs", "Labs", "flask", "core:home", ("core:home", "labs")),)),
    MenuGroup(
        "Infrastructure",
        (
            MenuItem("hosts", "Hosts", "server", "hosts:list", ("hosts",), ADMIN),
            MenuItem("images", "Images", "layers", "images:list", ("images",), ADMIN),
            MenuItem(
                "templates", "Templates", "box", "templates:list", ("templates", "stacks"), ADMIN
            ),
            MenuItem("packs", "Packs", "paperclip", "packs:list", ("packs",), ADMIN),
        ),
    ),
    MenuGroup(
        "Administration",
        (
            MenuItem("teams", "Teams", "team", "accounts:teams", TEAM_ROUTES, ADMIN),
            MenuItem(
                "activity",
                "Activity",
                "history",
                "operations:activity",
                # ``audit``: the tab an edition may add.
                ("operations", "audit"),
                ADMIN,
            ),
            MenuItem("settings", "Settings", "gear", "core:settings", ("core:settings",), ADMIN),
        ),
    ),
)


def _url(name: str) -> str | None:
    """Reverse ``name``, or return None while its route does not exist."""
    try:
        return reverse(name)
    except NoReverseMatch:
        return None


def _is_active(item: MenuItem, request: HttpRequest) -> bool:
    """Return True when the current route belongs to ``item``."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        return False
    return match.namespace in item.active_on or match.view_name in item.active_on


def _lab_count(request: HttpRequest) -> int:
    """Number of labs the user of ``request`` can read (the Labs list)."""
    return Lab.objects.visible_to(request.user).count()


#: Counters of the rail entries, by key: called only when the template shows them.
COUNTS = {"labs": _lab_count}


def build_menu(request: HttpRequest) -> list[dict]:
    """Return the rail groups visible to the user of ``request``.

    Each link carries its URL, active state and, for Labs, a lazy ``count`` (one query, run
    when the rail renders).
    """
    # One role lookup per distinct ``roles`` tuple, not one per entry.
    allowed = cache(lambda roles: not roles or user_has_role(request.user, roles))
    groups = []
    for group in MENU:
        items = [
            {
                "key": item.key,
                "label": item.label,
                "icon": item.icon,
                "url": _url(item.url_name),
                "active": _is_active(item, request),
                "count": (lambda c=COUNTS[item.key]: c(request)) if item.key in COUNTS else None,
            }
            for item in group.items
            if allowed(item.roles)
        ]
        if items:
            groups.append({"title": group.title, "items": items})
    return groups
