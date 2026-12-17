"""Lab list, creation, settings and shares.

The views stay thin: filters of the lab list, its counters, the host choices of the
new lab dialog, the settings saves and the share changes live here.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

from django.db import IntegrityError, transaction
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Q, QuerySet, Value, When

from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.core import events
from apps.core.allowed import denied_hosts
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare
from apps.labs.services.access import Access, has_access

logger = logging.getLogger(__name__)

#: Tabs of the lab list: every visible lab, mine, shared with me.
SCOPES = ("all", "mine", "shared")
#: Host states in which a new lab cannot be created (new lab dialog).
CLOSED_HOST_STATUSES = (Host.Status.MAINTENANCE, Host.Status.PENDING)


class RenameRefused(ValueError):
    """The lab cannot be renamed: it is deployed."""


def rename_refusal(lab: Lab) -> str:
    """Say why ``lab`` cannot be renamed in its current state."""
    return (
        f"A {lab.get_state_display().lower()} lab cannot be renamed: containerlab uses the name "
        "in its container names. Stop the lab to rename it."
    )


class ShareRefused(ValueError):
    """The share cannot be added (owner, unknown user or team, already shared)."""


def parse_tags(text: str) -> list[str]:
    """Split ``"OSPF, area 0"`` into ``["ospf", "area-0"]``, without blanks or repeats.

    One spelling per tag, so the Tag filter and the chips are not ambiguous: lowercase, and
    spaces inside a tag become ``-`` (a chip with a space reads as two tags).
    """
    tags: list[str] = []
    for part in text.split(","):
        tag = "-".join(part.lower().split())
        if tag and tag not in tags:
            tags.append(tag)
    return tags


@dataclass
class LabFilters:
    """Toolbar filters of the lab list, as read from the query string."""

    scope: str = "all"
    q: str = ""
    host: str = ""
    state: str = ""
    owner: str = ""
    team: str = ""
    tag: str = ""

    @classmethod
    def from_query(cls, query) -> LabFilters:
        """Read the filters from ``request.GET``; unknown values are dropped."""
        scope = query.get("scope", "all")
        state = query.get("state", "")
        return cls(
            scope=scope if scope in SCOPES else "all",
            q=query.get("q", "").strip(),
            host=_digits(query.get("host", "")),
            state=state if state in Lab.State.values else "",
            owner=_digits(query.get("owner", "")),
            team=_digits(query.get("team", "")),
            tag=query.get("tag", "").strip(),
        )

    @property
    def active(self) -> bool:
        """True when a toolbar filter (not the scope tab) narrows the list."""
        return any((self.q, self.host, self.state, self.owner, self.team, self.tag))


def _digits(value: str) -> str:
    """Return ``value`` when it is an id, else ``""``."""
    return value if value.isdigit() else ""


def scoped_labs(user, scope: str) -> QuerySet[Lab]:
    """Return the labs of the tab ``scope`` visible to ``user``."""
    labs = Lab.objects.visible_to(user)
    if scope == "mine":
        return labs.filter(owner=user)
    if scope == "shared":
        return labs.exclude(owner=user)
    return labs


def filter_labs(user, filters: LabFilters) -> QuerySet[Lab]:
    """Return the rows of the lab list: visible labs of the tab, narrowed by the toolbar.

    The team filter keeps the labs shared with that team.
    """
    labs = scoped_labs(user, filters.scope)
    if filters.q:
        labs = labs.filter(name__icontains=filters.q)
    if filters.host:
        labs = labs.filter(host_id=filters.host)
    if filters.state:
        labs = labs.filter(state=filters.state)
        if filters.state in Lab.HOST_STATES:
            # A lab of an offline host shows as unknown, not in its last known state.
            labs = labs.exclude(host__status=Host.Status.OFFLINE)
    if filters.owner:
        labs = labs.filter(owner_id=filters.owner)
    if filters.team:
        labs = labs.filter(pk__in=LabShare.objects.filter(team_id=filters.team).values("lab"))
    if filters.tag:
        labs = labs.filter(tags__contains=[filters.tag])
    return (
        labs.select_related("host", "owner")
        .annotate(node_count=Count("nodes", distinct=True), state_rank=state_rank())
        .order_by("state_rank", "name", "id")
    )


#: Order of the states in the lab list: the labs that need a look first (degraded), then the
#: ones up, paused, on their way, and last the ones down.
LIST_STATE_ORDER = (
    Lab.State.DEGRADED,
    Lab.State.RUNNING,
    Lab.State.PAUSED,
    Lab.State.RESUMING,
    Lab.State.DEPLOYING,
    Lab.State.PAUSING,
    Lab.State.STOPPING,
    Lab.State.FAILED,
    Lab.State.STOPPED,
    Lab.State.DRAFT,
)


def state_rank() -> Case:
    """The place of the state of a lab in ``LIST_STATE_ORDER``, as a query expression."""
    return Case(
        *(When(state=state, then=Value(rank)) for rank, state in enumerate(LIST_STATE_ORDER)),
        default=Value(len(LIST_STATE_ORDER)),
        output_field=IntegerField(),
    )


def scope_counts(user) -> dict[str, int]:
    """Return the number of labs of each tab of the lab list."""
    labs = Lab.objects.visible_to(user)
    total = labs.count()
    mine = labs.filter(owner=user).count()
    return {"all": total, "mine": mine, "shared": total - mine}


@dataclass
class LabCounts:
    """KPIs of the lab list, over the labs the user sees."""

    running: int = 0
    degraded: int = 0
    paused: int = 0
    failed: int = 0
    failed_names: list[str] = field(default_factory=list)


def lab_counts(user) -> LabCounts:
    """Return the KPIs of the labs visible to ``user``.

    Running counts degraded labs too: they are deployed and up, with a node down. A lab of an
    offline host is in no live tile: the list shows it as unknown.
    """
    labs = Lab.objects.filter(pk__in=Lab.objects.visible_to(user).values("pk"))
    states = Lab.State
    live = ~Q(host__status=Host.Status.OFFLINE)
    totals = labs.aggregate(
        running=Count("pk", filter=Q(state__in=[states.RUNNING, states.DEGRADED]) & live),
        degraded=Count("pk", filter=Q(state=states.DEGRADED) & live),
        paused=Count("pk", filter=Q(state=states.PAUSED) & live),
        failed=Count("pk", filter=Q(state=states.FAILED)),
    )
    failed_names = list(labs.filter(state=states.FAILED).values_list("name", flat=True)[:3])
    return LabCounts(failed_names=failed_names, **totals)


def filter_options(user) -> dict:
    """Return the choices of the toolbar selects: hosts, owners, teams, tags and states in use
    (the states in the order of the list).

    Like hosts and owners, the teams are those of the labs ``user`` sees: the teams the labs
    are shared with (the team filter keeps those labs).
    """
    labs = Lab.objects.visible_to(user)
    lab_ids = labs.values("pk")
    tags = sorted({tag for row in labs.values_list("tags", flat=True) for tag in row})
    in_use = set(labs.values_list("state", flat=True).distinct())
    return {
        "hosts": Host.objects.filter(labs__in=lab_ids).distinct().order_by("name"),
        "owners": User.objects.filter(owned_labs__in=lab_ids).distinct().order_by("username"),
        "teams": Team.objects.filter(lab_shares__lab__in=lab_ids).distinct().order_by("name"),
        "tags": tags,
        "states": [(state.value, state.label) for state in LIST_STATE_ORDER if state in in_use],
    }


def deployed_lab_counts() -> dict[int, int]:
    """Return the number of deployed labs per host id."""
    rows = (
        Lab.objects.filter(state__in=Lab.DEPLOYED_STATES)
        .values("host_id")
        .annotate(n=Count("pk"))
        .values_list("host_id", "n")
    )
    return dict(rows)


@dataclass
class HostChoice:
    """One host of the new lab and import dialogs, with what helps to pick it."""

    host: Host
    deployed: int
    open: bool

    @property
    def label(self) -> str:
        """``lab-host-1 · 3 labs · 61 GB free``, or the reason it cannot be picked.

        A host that can be picked but is not online says so (``lab-host-1 · offline · ...``):
        the lab can be created there, not started until the host is back.
        """
        if not self.open:
            return f"{self.host.name} · {self.host.get_status_display().lower()}"
        parts = [self.host.name]
        if self.host.status != Host.Status.ONLINE:
            parts.append(self.host.get_status_display().lower())
        parts.append(f"{self.deployed} {'lab' if self.deployed == 1 else 'labs'}")
        free = self.host.host_facts.disk_free_gb
        if free is not None:
            parts.append(f"{free} GB free")
        return " · ".join(parts)


def host_choices(user) -> list[HostChoice]:
    """Return the hosts ``user`` may use, for the new lab dialog; hosts in maintenance or pending
    are closed."""
    deployed = deployed_lab_counts()
    return [
        HostChoice(host, deployed.get(host.pk, 0), host.status not in CLOSED_HOST_STATUSES)
        for host in Host.objects.exclude(pk__in=denied_hosts(user)).order_by("name")
    ]


def open_hosts(user) -> QuerySet[Host]:
    """Return the hosts ``user`` can create a lab on."""
    hosts = Host.objects.exclude(status__in=CLOSED_HOST_STATUSES)
    return hosts.exclude(pk__in=denied_hosts(user)).order_by("name")


def auto_host(choices: Iterable[HostChoice] | None = None, user=None) -> Host | None:
    """Return the host NetStudio picks for a new lab when the user leaves Host on Automatic.

    Eligible: an online host (so not in maintenance, not pending, offline or in error). Among
    them, the one with the most free memory, then the most free disk (as the daemon last
    reported them; a host that has not reported one comes after the others on it), then the
    fewest deployed labs, then the name. None when no host is eligible.
    ``choices`` are the ``host_choices()`` already read by the caller; else those of ``user``.
    """
    eligible = [
        choice
        for choice in (host_choices(user) if choices is None else choices)
        if choice.host.status == Host.Status.ONLINE
    ]
    if not eligible:
        return None

    def rank(choice: HostChoice) -> tuple:
        facts = choice.host.host_facts
        memory, disk = facts.memory_free_bytes, facts.disk_free_bytes
        return (
            memory is None,
            -(memory or 0),
            disk is None,
            -(disk or 0),
            choice.deployed,
            choice.host.name,
        )

    return min(eligible, key=rank).host


def create_lab(lab: Lab, owner, shares: Iterable[str] = (), access: str = "read") -> Lab:
    """Save a new draft ``lab`` owned by ``owner`` (Create).

    ``lab.everyone_access`` comes from the dialog; ``shares`` are the users and teams it
    picked (``user:<id>``, ``team:<id>``), each shared with ``access``.
    """
    with transaction.atomic():
        lab.owner = owner
        lab.save()
        events.record("lab.created", f"Lab {lab.name} on host {lab.host.name}", user=owner)
        for target in shares:
            add_share(lab, target, access)
    logger.info("Lab %s (%s) created by %s on host %s", lab.pk, lab.name, owner, lab.host_id)
    return lab


def update_lab(lab: Lab) -> None:
    """Save the settings of ``lab`` (name, description, tags, image update setting).

    The name changes only while the lab is draft or stopped. The state is read under
    a row lock, so a start that began after the form was checked still refuses the rename.

    Raises:
        RenameRefused: the name changed and the lab is deployed.
    """
    with transaction.atomic():
        current = Lab.objects.select_for_update().only("name", "state").get(pk=lab.pk)
        if lab.name != current.name and not current.is_editable:
            raise RenameRefused(rename_refusal(current))
        names = ["name", "description", "tags", "update_images_at_start"]
        changes = events.saved_changes(lab, names)
        lab.save(update_fields=[*names, "updated_at"])
        if changes:
            events.record("lab.settings_changed", f"Lab {current.name}", changes=changes)
    logger.info("Lab %s settings saved", lab.pk)


def update_network(lab: Lab) -> None:
    """Save the management network settings of ``lab``: outbound access, and
    isolated or an external network of the host (with its subnet)."""
    names = ["mgmt_outbound", "mgmt_external", "mgmt_subnet"]
    changes = events.saved_changes(lab, names)
    lab.save(update_fields=[*names, "updated_at"])
    if changes:
        events.record("lab.network_changed", f"Lab {lab.name}", changes=changes)
    logger.info("Lab %s management network saved", lab.pk)


# Shares.


def can_manage_shares(user, lab: Lab) -> bool:
    """True for admin access on ``lab``: its owner, administrators and admin shares."""
    return user.is_authenticated and has_access(user, lab, Access.ADMIN)


def share_candidates(lab: Lab) -> dict[str, QuerySet]:
    """Return the users and teams ``lab`` can still be shared with.

    Users without a role (waiting for an administrator) and inactive accounts are left out.
    """
    shares = lab.shares.all()
    users = shareable_users(lab.owner_id).exclude(
        pk__in=shares.filter(user__isnull=False).values("user")
    )
    teams = Team.objects.exclude(pk__in=shares.filter(team__isnull=False).values("team"))
    return {"users": users, "teams": teams.order_by("name")}


def shareable_users(owner_id: int | None) -> QuerySet[User]:
    """Return the active users with a role, but the owner: who a lab can be shared with."""
    return (
        User.objects.filter(is_active=True, groups__isnull=False)
        .exclude(pk=owner_id)
        .distinct()
        .order_by("username")
    )


def set_everyone_access(lab: Lab, access: str) -> None:
    """Share ``lab`` with every user at ``access``, or stop it with ``""``.

    The user and team shares stay: each keeps its level when it is higher.
    """
    lab.everyone_access = access
    changes = events.saved_changes(lab, ["everyone_access"])
    lab.save(update_fields=["everyone_access", "updated_at"])
    if changes:
        events.record("lab.everyone_changed", f"Lab {lab.name}", changes=changes)
    logger.info("Lab %s shared with everyone: %s", lab.pk, access or "no")


def share_rows(lab: Lab) -> QuerySet[LabShare]:
    """Return the shares of ``lab``: teams first, then users, with their member counts.

    ``user_is_viewer``: the share is for a user of the viewer role, who never gets write
    access whatever the share says.
    """
    viewer = User.groups.through.objects.filter(
        user_id=OuterRef("user_id"), group__name=Role.VIEWER.value
    )
    return (
        lab.shares.select_related("user", "team")
        .annotate(member_count=Count("team__memberships", distinct=True))
        .annotate(user_is_viewer=Exists(viewer))
        .order_by("team__name", "user__username")
    )


def share_name(share: LabShare) -> str:
    """Return the name shown for ``share``: the team name, or the user's full name."""
    if share.team_id:
        return share.team.name
    return share.user.get_full_name() or share.user.get_username()


def _share_target(share: LabShare) -> str:
    """Return the object of an event about ``share``."""
    who = f"team {share.team.name}" if share.team_id else f"user {share.user.get_username()}"
    return f"Lab {share.lab.name} with {who}"


def add_share(lab: Lab, target: str, access: str) -> LabShare:
    """Share ``lab`` with ``target`` (``user:<id>`` or ``team:<id>``) with ``access``."""
    kind, _, pk = target.partition(":")
    candidates = share_candidates(lab)
    if kind == "user" and pk.isdigit():
        user = candidates["users"].filter(pk=pk).first()
        if user is None:
            raise ShareRefused("Pick a user the lab is not shared with yet.")
        values = {"user": user}
    elif kind == "team" and pk.isdigit():
        team = candidates["teams"].filter(pk=pk).first()
        if team is None:
            raise ShareRefused("Pick a team the lab is not shared with yet.")
        values = {"team": team}
    else:
        raise ShareRefused("Pick a user or a team.")
    try:
        with transaction.atomic():
            share = LabShare.objects.create(lab=lab, access=access, **values)
            events.record(
                "lab.shared",
                _share_target(share),
                changes=[("Access", "", share.get_access_display())],
            )
    except IntegrityError as exc:
        raise ShareRefused("The lab is already shared with them.") from exc
    logger.info("Lab %s shared with %s (%s)", lab.pk, share.user or share.team, access)
    return share


def set_share_access(share: LabShare, access: str) -> None:
    """Change the access given by ``share``."""
    share.access = access
    changes = events.saved_changes(share, ["access"])
    if changes:
        events.record("lab.share_changed", _share_target(share), changes=changes)
    share.save(update_fields=["access", "updated_at"])
    logger.info("Share %s of lab %s set to %s", share.pk, share.lab_id, access)


def remove_share(share: LabShare) -> None:
    """Remove ``share``: its user or team loses that access to the lab."""
    share_id, lab_id = share.pk, share.lab_id
    events.record("lab.unshared", _share_target(share))
    share.delete()
    logger.info("Share %s of lab %s removed", share_id, lab_id)
