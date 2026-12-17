"""Team forms ("New team" dialog): name, description and members, and the
role of a user (Users tab)."""

from django import forms
from django.conf import settings
from django.db.models import Q, QuerySet

from apps.accounts.models import Team, User
from apps.accounts.roles import Role
from apps.core.edition import TeamSource, call
from apps.core.widgets import AdvancedSelectMultiple

_INPUT = {"class": "form-control", "autocomplete": "off"}


class MemberChoiceField(forms.ModelMultipleChoiceField):
    """Users ticked as members, shown by full name.

    ``kept``: members that come from elsewhere (``TeamSource``). They are not offered, and stay
    whatever is posted.
    """

    kept: frozenset[int] = frozenset()

    def clean(self, value) -> QuerySet[User]:
        """Return the users picked and those kept."""
        kept = {str(pk) for pk in self.kept}
        picked = super().clean([item for item in value or [] if str(item) not in kept])
        return User.objects.filter(Q(pk__in=picked.values("pk")) | Q(pk__in=self.kept))

    def label_from_instance(self, obj: User) -> str:
        """Show the full name, or the username."""
        return obj.get_full_name() or obj.get_username()


class TeamForm(forms.ModelForm):
    """Create a team or edit its name, description and members.

    ``members`` lists the active users, plus the inactive ones already in the team so that
    saving the dialog does not drop them silently.
    """

    members = MemberChoiceField(
        queryset=User.objects.none(),
        required=False,
        widget=AdvancedSelectMultiple(placeholder="Add a member", search="Search a user..."),
        error_messages={"invalid_choice": "Pick users from the list."},
    )

    class Meta:
        model = Team
        fields = ["name", "description"]
        widgets = {
            "name": forms.TextInput(attrs=_INPUT),
            "description": forms.TextInput(attrs=_INPUT),
        }

    def __init__(self, *args, posted=None, **kwargs) -> None:
        """Offer the users; tick the current members of an existing team. ``posted``: all the dialog
        sent, for the form of the edition (``Edition.team_form``)."""
        super().__init__(*args, **kwargs)
        self.added = call(settings.EDITION.team_form, posted, self.instance)
        users = User.objects.filter(is_active=True)
        #: Where the team takes members from besides this dialog, and those it took.
        self.source: TeamSource | None = None
        self.source_members: list[User] = []
        if self.instance.pk:
            users = users | User.objects.filter(team_memberships__team=self.instance)
            members = list(self.instance.members.order_by("first_name", "username"))
            sources = call(settings.EDITION.team_sources, default={})
            self.source = sources.get(self.instance.pk)
            if self.source:
                self.source_members = [user for user in members if user.pk in self.source.users]
                self.fields["members"].kept = frozenset(user.pk for user in self.source_members)
                users = users.exclude(pk__in=self.source.users)
            self.initial.setdefault(
                "members", [user for user in members if user not in self.source_members]
            )
        self.fields["members"].queryset = users.distinct().order_by("first_name", "username")

    def clean_name(self) -> str:
        """Refuse a name that differs from another team's only by case or spaces."""
        name = " ".join(self.cleaned_data["name"].split())
        taken = Team.objects.filter(name__iexact=name).exclude(pk=self.instance.pk)
        if taken.exists():
            raise forms.ValidationError("Another team has this name.")
        return name

    def clean(self) -> dict:
        """Check the fields of the edition too."""
        if self.added is not None and self.added.is_bound and not self.added.is_valid():
            self.add_error(None, "Check the fields marked below.")
        return super().clean()


class UserRoleForm(forms.Form):
    """The role of a user."""

    role = forms.ChoiceField(
        choices=Role.choices, error_messages={"invalid_choice": "Pick one of the three roles."}
    )
