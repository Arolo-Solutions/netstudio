"""Teams and users page: what it lists and what it changes.

Teams are groups of users that labs are shared with; roles are separate (``roles.py``).
Only administrators reach these services (``RoleRequiredMixin`` on the views).
"""

import logging
from collections.abc import Iterable

from django.db import transaction
from django.db.models import Count, Prefetch, QuerySet

from apps.accounts.models import Team, TeamMembership, User
from apps.accounts.roles import Role
from apps.accounts.services.roles import get_role, set_role
from apps.core import events

logger = logging.getLogger(__name__)


class TeamChangeRefused(ValueError):
    """The change cannot be made; the message says why, for the user."""


def teams_overview() -> QuerySet[Team]:
    """Return every team with ``member_count``, its members and the labs shared with it."""
    return Team.objects.annotate(member_count=Count("memberships", distinct=True)).prefetch_related(
        "lab_shares__lab",
        Prefetch(
            "members",
            queryset=User.objects.prefetch_related("groups").order_by("first_name", "username"),
        ),
    )


def users_overview() -> QuerySet[User]:
    """Return every user with ``owned_lab_count``, their role group and their teams."""
    return (
        User.objects.annotate(owned_lab_count=Count("owned_labs", distinct=True))
        .prefetch_related("groups", "teams")
        .order_by("first_name", "username")
    )


def role_of_listed(user: User) -> Role | None:
    """Return the role of a user of ``users_overview()`` from its prefetched groups."""
    for group in user.groups.all():
        if group.name in Role.values:
            return Role(group.name)
    return None


def save_team(team: Team, members: Iterable[User]) -> Team:
    """Save ``team`` and make ``members`` its exact member list, in one transaction.

    A user taken out of the team loses the access the team's lab shares gave them.
    """
    wanted = {user.pk for user in members}
    with transaction.atomic():
        created = team.pk is None
        changes = events.saved_changes(team)
        team.save()
        current = set(team.memberships.values_list("user_id", flat=True))
        team.memberships.filter(user_id__in=current - wanted).delete()
        TeamMembership.objects.bulk_create(
            TeamMembership(team=team, user_id=pk) for pk in sorted(wanted - current)
        )
        changed = wanted ^ current if events.enabled() else set()
        names = dict(User.objects.filter(pk__in=changed).values_list("pk", "username"))
        changes += [(f"Member {names[pk]}", "no", "yes") for pk in sorted(changed & wanted)]
        changes += [(f"Member {names[pk]}", "yes", "no") for pk in sorted(changed & current)]
        if created or changes:
            code = "team.created" if created else "team.changed"
            events.record(code, f"Team {team.name}", changes=changes)
    logger.info(
        "Team %s saved: %d member(s) added, %d removed",
        team.pk,
        len(wanted - current),
        len(current - wanted),
    )
    return team


def change_role(actor: User, user: User, role: Role | str) -> None:
    """Give ``user`` the role ``role``, as the administrator ``actor``.

    An administrator cannot change their own role: NetStudio would otherwise be left without an
    administrator when the last one demotes themselves. The last active administrator is not
    demoted either, and a demoted superuser stops being one.
    """
    if role not in Role.values:
        raise TeamChangeRefused("Pick one of the three roles.")
    if actor.pk == user.pk:
        raise TeamChangeRefused("You cannot change your own role. Ask another administrator.")
    if role != Role.ADMINISTRATOR:
        # Imported here: the users service imports this module for TeamChangeRefused.
        from apps.accounts.services.users import is_last_active_administrator

        if is_last_active_administrator(user):
            raise TeamChangeRefused(
                "This is the last active administrator: make another administrator first."
            )
    with transaction.atomic():
        before = None
        if events.enabled():
            before = Role.ADMINISTRATOR if user.is_superuser else get_role(user)
        set_role(user, role)
        if before != role:
            events.record(
                "user.role_changed",
                f"User {user.get_username()}",
                user=actor,
                changes=[("Role", before.label if before else "", Role(role).label)],
            )
        if role != Role.ADMINISTRATOR and user.is_superuser:
            # A superuser counts as an administrator whatever its group: without this, the
            # new role would show in the list and change nothing.
            user.is_superuser = False
            user.is_staff = False
            user.save(update_fields=["is_superuser", "is_staff", "updated_at"])
    logger.info("User %s changed the role of user %s to %s", actor.pk, user.pk, role)


def display_name(user: User) -> str:
    """Return the full name of ``user``, or the username."""
    return user.get_full_name() or user.get_username()
