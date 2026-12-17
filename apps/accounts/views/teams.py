"""Teams and users page, administrators only.

``/teams/?tab=teams|users|tokens``: the Teams tab lists the teams with their member count and the
labs shared with them; members are ticked in the team dialog. The Users tab sets the role of each
user; the API tokens tab lists every personal API token, which an administrator revokes there.
Dialogs (new team, edit, delete) load into ``#modal-container``. A successful HTMX POST answers with
the Teams tab out of band plus ``close-modal`` and ``notify``; an invalid form comes back with
status 422. Without htmx the same URLs render a full page and redirect to the page after a POST.
"""

from django.conf import settings
from django.contrib import messages
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.accounts.forms import TeamForm, UserRoleForm
from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.accounts.services import teams as service
from apps.accounts.services.team_crud import TeamCrud
from apps.accounts.services.user_crud import UserCrud
from apps.accounts.sso import sign_in_role, sso_enabled
from apps.core.edition import call
from apps.core.errors import Conflict, Invalid
from apps.core.htmx import end_with_swap, hx_notify, hx_trigger, is_htmx, vary_on_htmx
from apps.core.mixins import RoleRequiredMixin
from apps.core.tables import Column, Table

TABS = ("teams", "users", "tokens")


def _page_url(tab: str = "teams") -> str:
    """URL of the page on ``tab``."""
    return reverse("accounts:teams") + f"?tab={tab}"


def teams_context() -> dict:
    """Context of the Teams tab: the teams with their members and shared labs."""
    teams = list(service.teams_overview())
    sources = call(settings.EDITION.team_sources, default={})
    usage = call(settings.EDITION.team_usage, teams)
    for team in teams:
        team.source = sources.get(team.pk)
        team.usage = usage.get(team.pk) if usage is not None else None
    return {
        "teams": teams,
        "team_count": len(teams),
        "has_sources": bool(sources),
        "usage_template": settings.EDITION.team_usage_template if usage is not None else "",
    }


#: Order of the Users tab: administrators, lab users, viewers, no role.
ROLE_ORDER = {role: rank for rank, role in enumerate(Role.values)}
#: Value of the role filter for the users without a role.
NO_ROLE = "none"

#: Columns of the Users tab: role and team filters in their headers, the search over
#: the name, the user name and the e-mail in the toolbar.
USER_COLUMNS = (
    Column("user", "User", sort=lambda user: (user.get_full_name() or user.username).lower()),
    Column(
        "role",
        "Role",
        sort=lambda user: ROLE_ORDER.get(user.role, len(ROLE_ORDER)),
        filter="role",
        all_label="All roles",
    ),
    Column("teams", "Teams", filter="team", all_label="All teams"),
    Column("labs", "Labs owned", sort=lambda user: user.owned_lab_count, css="p2-num"),
    Column("login", "Last sign-in", sort=lambda user: user.last_login),
    Column("actions"),
)


def users_table(request: HttpRequest) -> Table:
    """The table of the Users tab, read from the query of the page the user sees."""
    table = Table(
        request,
        id="users-table",
        columns=USER_COLUMNS,
        default_sort="role",
        url=reverse("accounts:teams"),
        keep=("tab",),
    )
    table.set_choices("role", [*Role.choices, (NO_ROLE, "No role")])
    table.set_choices("team", Team.objects.order_by("name").values_list("pk", "name"))
    return table


def users_context(request: HttpRequest) -> dict:
    """Context of the Users tab: the users the search and the filters keep, by role then by
    name unless a header sorts them, one page."""
    table = users_table(request)
    users = service.users_overview()
    if table.search:
        q = table.search
        users = users.filter(
            Q(username__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(email__icontains=q)
        )
    role = table.value("role")
    if role == NO_ROLE:
        users = users.exclude(groups__name__in=Role.values)
    elif role:
        users = users.filter(groups__name=role)
    if team := table.value("team"):
        users = users.filter(teams__id=team)
    users = list(users)
    for user in users:
        user.role = service.role_of_listed(user)
    return {
        "users": table.paginate(table.sort_rows(users)),
        "users_table": table,
        "user_count": User.objects.count(),
        "me": request.user,
        "role_choices": Role.choices,
        # Same story as the sign-in page: SSO accounts only when OIDC is configured.
        "sso_enabled": sso_enabled(),
        "sign_in_role": sign_in_role(),
    }


def tokens_context(request: HttpRequest) -> dict:
    """Context of the API tokens tab: every token, newest first."""
    # Imported here: accounts is below the api app, which imports the accounts models.
    from apps.api.services.tokens import visible_tokens

    tokens = visible_tokens(request.user).order_by("-created_at", "-id")
    return {"tokens": tokens, "token_count": tokens.count(), "show_user": True}


def _done(request: HttpRequest, message: str) -> HttpResponse:
    """Answer a successful POST: refreshed Teams tab and toast (htmx), or redirect."""
    if not is_htmx(request):
        messages.success(request, message)
        return redirect(_page_url("teams"))
    context = teams_context()
    response = render(request, "team/partials/oob_teams.html", context)
    return end_with_swap(response, message)


def posted_team(request: HttpRequest) -> dict:
    """Return the post of the team dialog as ``TeamCrud`` takes it: no member ticked is an
    empty member list, not a list left as it was."""
    return {
        "name": request.POST.get("name", ""),
        "description": request.POST.get("description", ""),
        "members": request.POST.getlist("members"),
    }


def _form_response(
    request: HttpRequest, form: TeamForm, team: Team | None, status: int = 200
) -> HttpResponse:
    """Render the team dialog (htmx) or the team form page."""
    context = {"form": form, "team": team}
    template = "team/form_modal.html" if is_htmx(request) else "team/form.html"
    return vary_on_htmx(render(request, template, context, status=status))


class TeamListView(RoleRequiredMixin, View):
    """The Teams and users page."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Render the page, or one tab body for htmx."""
        tab = request.GET.get("tab", "teams")
        added = {item.key: item for item in call(settings.EDITION.team_tabs, request, default=())}
        if tab not in TABS and tab not in added:
            tab = "teams"
        context = {"tab": tab, "added_tabs": added.values(), "added_tab": added.get(tab)}
        if tab in added:
            context.update(added[tab].context)
            if is_htmx(request):
                return vary_on_htmx(render(request, added[tab].template, context))
        if is_htmx(request):
            if tab == "users" and request.headers.get("HX-Target") == "users-table":
                context.update(users_context(request))
                table = context["users_table"]
                response = render(request, "team/partials/users_table.html", context)
                return vary_on_htmx(table.respond(request, response))
            if tab == "users":
                context.update(users_context(request))
            elif tab == "tokens":
                context.update(tokens_context(request))
            else:
                context.update(teams_context())
            return vary_on_htmx(render(request, f"team/partials/tab_{tab}.html", context))
        context.update(teams_context())
        context.update(users_context(request))
        context.update(tokens_context(request))
        return vary_on_htmx(render(request, "team/list.html", context))


class TeamCreateView(RoleRequiredMixin, View):
    """New team."""

    def get(self, request: HttpRequest) -> HttpResponse:
        """Show the empty form."""
        return _form_response(request, TeamForm(), None)

    def post(self, request: HttpRequest) -> HttpResponse:
        """Save the team, or show the errors."""
        try:
            team = TeamCrud(request.user).create(posted_team(request), request.POST)
        except Invalid as error:
            return _form_response(request, error.form, None, status=422)
        return _done(request, f"Team {team.name} created")


class TeamEditView(RoleRequiredMixin, View):
    """Edit the name, description and members of a team."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Show the form."""
        team = get_object_or_404(Team, pk=pk)
        return _form_response(request, TeamForm(instance=team), team)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Save the changes, or show the errors."""
        team = get_object_or_404(Team, pk=pk)
        try:
            team = TeamCrud(request.user).update(pk, posted_team(request), request.POST)
        except Invalid as error:
            return _form_response(request, error.form, team, status=422)
        return _done(request, f"Team {team.name} saved")


class TeamDeleteView(RoleRequiredMixin, View):
    """Delete a team: its members lose the access its lab shares gave them."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Ask for confirmation."""
        teams = Team.objects.annotate(
            member_count=Count("memberships", distinct=True),
            share_count=Count("lab_shares", distinct=True),
        )
        team = get_object_or_404(teams, pk=pk)
        htmx = is_htmx(request)
        template = "team/delete_modal.html" if htmx else "team/confirm_delete.html"
        return vary_on_htmx(render(request, template, {"team": team}))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Delete the team, its memberships and its lab shares (``CASCADE``)."""
        get_object_or_404(Team, pk=pk)
        name = TeamCrud(request.user).delete(pk)["deleted"]
        return _done(request, f"Team {name} deleted")


def _needs_confirm(listed: User, role: str, actor: User) -> bool:
    """Return True when the change is confirmed first: it makes a lab owner a viewer, or it
    makes someone an administrator.

    A viewer can only read the labs that stay theirs; an administrator can do everything, so a
    slip of the select must not grant it. The own role is refused by the service, without a
    confirmation.
    """
    if listed.pk == actor.pk or service.role_of_listed(listed) == role:
        return False
    if role == Role.ADMINISTRATOR:
        return True
    return role == Role.VIEWER and listed.owned_lab_count > 0


class UserRoleView(RoleRequiredMixin, View):
    """Change the role of a user (Users tab)."""

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Roles are changed from the Users tab."""
        return redirect(_page_url("users"))

    def _row(self, request: HttpRequest, user: User) -> dict:
        """Context of the row of ``user``, with the role in force."""
        listed = service.users_overview().get(pk=user.pk)
        listed.role = service.role_of_listed(listed)
        return {"u": listed, "me": request.user, "role_choices": Role.choices}

    def _confirm(self, request: HttpRequest, user: User, role: Role) -> HttpResponse:
        """Ask before making a lab owner a viewer or anyone an administrator: a dialog (htmx)
        or a page.

        Through htmx the dialog goes into ``#modal-container`` and the row comes back out of band
        with the role still in force, so Cancel leaves a select that tells the truth.
        """
        context = {**self._row(request, user), "new_role": role}
        if not is_htmx(request):
            return vary_on_htmx(render(request, "team/confirm_role.html", context))
        response = render(request, "team/role_confirm_modal.html", context)
        response["HX-Retarget"] = "#modal-container"
        response["HX-Reswap"] = "innerHTML"
        return vary_on_htmx(response)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Set the role; the row comes back with the role in force and a toast."""
        user = get_object_or_404(User, pk=pk)
        form = UserRoleForm(request.POST)
        ok = False
        if not form.is_valid():
            message = form.errors["role"][0]
        else:
            role = Role(form.cleaned_data["role"])
            listed = service.users_overview().get(pk=user.pk)
            if request.POST.get("confirm") != "1" and _needs_confirm(listed, role, request.user):
                return self._confirm(request, user, role)
            try:
                UserCrud(request.user).set_role(user.pk, role)
            except Conflict as refused:
                message = refused.message
            else:
                ok = True
                # The label of the select (Lab user, Viewer), as the admin picked it.
                message = f"{service.display_name(user)} is now {role.label}"
        if not is_htmx(request):
            (messages.success if ok else messages.error)(request, message)
            return redirect(_page_url("users"))
        response = render(request, "team/partials/user_row.html", self._row(request, user))
        hx_notify(response, message, "success" if ok else "error")
        if ok:
            hx_trigger(
                response,
                "close-modal",
                {"modal_id": "role-confirm-modal"},
                header="HX-Trigger-After-Settle",
            )
        return vary_on_htmx(response)
