"""Lab forms: new lab and import dialogs, Settings tab."""

from django import forms

from apps.accounts.models import Team
from apps.core.widgets import AdvancedSelect, AdvancedSelectMultiple
from apps.hosts.forms.host import InvalidClassMixin
from apps.hosts.models import Host, HostExternalNetwork
from apps.labs.forms.share import EVERYONE, SELECTED, ShareModeForm, everyone_level
from apps.labs.models import Lab, LabShare
from apps.labs.services.clab_files import (
    MAX_TOPOLOGY_BYTES,
    MAX_ZIP_BYTES,
    FileRefused,
    read_clab_zip,
)
from apps.labs.services.external import ISOLATED, set_mgmt_network
from apps.labs.services.labs import (
    auto_host,
    open_hosts,
    parse_tags,
    rename_refusal,
    shareable_users,
)

_INPUT = {"class": "form-control", "autocomplete": "off"}
_MONO = {"class": "form-control ns-mono", "autocomplete": "off"}
_SELECT = {"class": "form-select"}

#: Largest ``.clab.yml`` accepted by the import dialog.
IMPORT_MAX_BYTES = MAX_TOPOLOGY_BYTES


class TagsField(forms.CharField):
    """Tags typed as ``ospf, training``, cleaned to a list."""

    def prepare_value(self, value):
        """Show a stored list as comma-separated text."""
        if isinstance(value, list | tuple):
            return ", ".join(value)
        return value

    def clean(self, value) -> list[str]:
        """Split on commas, drop blanks and repeats, check each tag length."""
        tags = parse_tags(super().clean(value) or "")
        for tag in tags:
            if len(tag) > 50:
                raise forms.ValidationError("A tag has 50 characters at most.")
        return tags


#: Value of the Import choice that follows the file: the external network the file names when
#: the host declares it, else isolated.
FROM_FILE = "file"


def network_choices(hosts, *, from_file: bool = False, short: bool = False) -> list:
    """Return the "Management network" choices: isolated, then the external networks of
    ``hosts`` grouped by host. ``from_file`` adds the Import default first.
    ``short``: the short labels of the new lab dialog (``Isolated (NAT)``,
    ``External: clab-devmgmt, no NAT``)."""
    choices: list = []
    if from_file:
        choices.append((FROM_FILE, "As in the file: external when the host has its network"))
    choices.append(
        (ISOLATED, "Isolated (NAT)" if short else "Isolated: own network of the lab, NAT (default)")
    )
    networks = (
        HostExternalNetwork.objects.filter(host__in=hosts)
        .select_related("host")
        .order_by("host__name", "docker_network")
    )
    groups: dict[str, list] = {}
    for network in networks:
        label = f"External: {network.docker_network}, no NAT" if short else network.label
        groups.setdefault(network.host.name, []).append((str(network.pk), label))
    choices.extend((f"On {host}", items) for host, items in groups.items())
    return choices


def clean_network(form: forms.Form, host: Host | None, value: str):
    """Return the external network ``value`` picks on ``host``, None for isolated (or the
    file's choice), adding the error to the form when it is a network of another host."""
    if value in ("", ISOLATED, FROM_FILE) or host is None:
        return None
    network = HostExternalNetwork.objects.filter(pk=value).first()
    if network is None or network.host_id != host.pk:
        form.add_error("mgmt_network", f"Pick isolated or an external network of {host.name}.")
        return None
    return network


class HostChoiceField(forms.ModelChoiceField):
    """A host, among the hosts that accept a new lab."""

    def label_from_instance(self, obj: Host) -> str:
        """Show the host name."""
        return obj.name


#: Host value of the new lab dialog (and of the API when ``host`` is left out): the host
#: ``auto_host()`` picks when the form is checked.
AUTO = "auto"

#: Access choice of the new lab dialog only: no share, no Everyone (you and the administrators).
PRIVATE = "private"
CREATE_MODE_CHOICES = [
    (EVERYONE, "Everyone"),
    (SELECTED, "Selected users and teams"),
    (PRIVATE, "Private: you and the administrators"),
]


class AutoHostChoiceField(HostChoiceField):
    """A host, or ``auto``: the host ``auto_host()`` picks, read again at each check."""

    #: Who creates the lab: only the hosts they may use are picked.
    user = None

    default_error_messages = {
        "no_auto": ("No host can take the lab now (none you can use is online): pick a host.")
    }

    def to_python(self, value):
        """Resolve ``auto`` to the picked host; refuse it when no host is eligible."""
        if value == AUTO:
            host = auto_host(user=self.user)
            if host is None:
                raise forms.ValidationError(self.error_messages["no_auto"], code="no_auto")
            return host
        return super().to_python(value)


class LabCreateForm(InvalidClassMixin, forms.ModelForm):
    """New lab dialog: name, host, description, tags and who can open it.

    Host: ``auto`` (the default) is the host ``auto_host()`` picks at submit time.

    Access: **Everyone** at one level
    (the default, read-only), **Selected users and teams**, ticked in ``shared_with``
    (``user:<id>``, ``team:<id>``), all at ``share_access``, or **Private** (you and the
    administrators: no share); each level is changed afterwards in Settings > Shares.
    """

    host = AutoHostChoiceField(
        queryset=Host.objects.none(),
        initial=AUTO,
        widget=AdvancedSelect(search="Search a host..."),
        error_messages={"required": "Pick a host.", "invalid_choice": "Pick a host."},
    )
    tags = TagsField(
        required=False,
        widget=forms.TextInput(attrs={**_INPUT, "placeholder": "ospf, training"}),
    )

    # Not required: a post without it (older clients, tests) is selected users and teams, so a
    # private lab when none is ticked.
    mode = forms.ChoiceField(
        choices=CREATE_MODE_CHOICES,
        initial=EVERYONE,
        required=False,
        widget=forms.Select(attrs={**_SELECT, "aria-label": "Access"}),
    )
    everyone_access = ShareModeForm.base_fields["everyone_access"]
    shared_with = forms.MultipleChoiceField(
        required=False,
        widget=AdvancedSelectMultiple(
            placeholder="Add users or teams", search="Search a user or a team..."
        ),
        error_messages={"invalid_choice": "Pick users and teams from the list."},
    )
    share_access = forms.ChoiceField(
        choices=LabShare.Access.choices,
        initial=LabShare.Access.READ,
        required=False,
        widget=forms.Select(attrs={**_SELECT, "aria-label": "Access of the selected users"}),
    )
    mgmt_network = forms.ChoiceField(
        label="Management network",
        initial=ISOLATED,
        required=False,
        widget=AdvancedSelect(search="Search a network..."),
        error_messages={"invalid_choice": "Pick isolated or an external network of the host."},
    )

    class Meta:
        model = Lab
        fields = ["name", "host", "description", "tags"]
        widgets = {
            "name": forms.TextInput(attrs={**_MONO, "placeholder": "dc-fabric"}),
            "description": forms.Textarea(attrs={**_INPUT, "rows": 2}),
        }

    def __init__(self, *args, owner=None, **kwargs) -> None:
        """Offer only the hosts that accept a new lab, and the users but ``owner`` and teams."""
        super().__init__(*args, **kwargs)
        self.fields["host"].queryset = open_hosts(owner)
        self.fields["host"].user = owner
        users = [
            (f"user:{user.pk}", user.get_full_name() or user.get_username())
            for user in shareable_users(owner.pk if owner else None)
        ]
        teams = [(f"team:{team.pk}", team.name) for team in Team.objects.order_by("name")]
        self.fields["shared_with"].choices = [("Users", users), ("Teams", teams)]
        self.fields["mgmt_network"].choices = network_choices(
            self.fields["host"].queryset, short=True
        )

    def clean(self) -> dict:
        """Set ``everyone_access``; the selected users and teams count only in their mode.

        The management network must be isolated or an external network of the chosen host.
        """
        cleaned = super().clean()
        cleaned["everyone_access"] = everyone_level(cleaned)
        cleaned["share_access"] = cleaned.get("share_access") or LabShare.Access.READ
        if cleaned["everyone_access"] or cleaned.get("mode") == PRIVATE:
            cleaned["shared_with"] = []
        cleaned["external_network"] = clean_network(
            self, cleaned.get("host"), cleaned.get("mgmt_network") or ""
        )
        return cleaned

    @property
    def has_share_targets(self) -> bool:
        """True when there is another user or a team to share the new lab with."""
        return any(group for _, group in self.fields["shared_with"].choices)

    @property
    def has_networks(self) -> bool:
        """True when a host offers an external network: the dialog shows the choice."""
        return len(self.fields["mgmt_network"].choices) > 1

    @property
    def more_open(self) -> bool:
        """True when the "More" section of the dialog opens: one of its fields (description,
        tags, management network) is in error or posted with a value that is not the default."""
        names = ("description", "tags", "mgmt_network")
        if any(name in self.errors for name in names):
            return True
        if not self.is_bound:
            return False
        description, tags = (str(self.data.get(name) or "").strip() for name in names[:2])
        network = self.data.get("mgmt_network")
        return bool(description or tags or network not in ("", None, ISOLATED))

    def save(self, commit: bool = True) -> Lab:
        """Copy the Everyone access and the management network onto the lab."""
        self.instance.everyone_access = self.cleaned_data["everyone_access"]
        set_mgmt_network(self.instance, self.cleaned_data.get("external_network"))
        return super().save(commit)


class LabDuplicateForm(InvalidClassMixin, forms.ModelForm):
    """Duplicate dialog: name and host of the copy (``#m-duplicate``).

    The same host is the default; any host that accepts a new lab can be picked. The model
    checks the name and that it is free on that host.
    """

    host = HostChoiceField(
        queryset=Host.objects.none(),
        widget=AdvancedSelect(search="Search a host..."),
        error_messages={"required": "Pick a host.", "invalid_choice": "Pick a host."},
    )

    class Meta:
        model = Lab
        fields = ["name", "host"]
        widgets = {"name": forms.TextInput(attrs=_MONO)}

    def __init__(self, *args, user=None, **kwargs) -> None:
        """Offer only the hosts that accept a new lab of ``user``."""
        super().__init__(*args, **kwargs)
        self.fields["host"].queryset = open_hosts(user)


class ClabFileForm(InvalidClassMixin, forms.Form):
    """A ``.clab.yml`` or a zip of it and its files (``read_clab_zip``): ``cleaned_data["text"]``
    is the topology, ``cleaned_data["files"]`` the zip (None for a YAML file). The Import of
    the Labs page and the Import of the menu of a lab."""

    file = forms.FileField(
        label="Topology file",
        # hx-preserve: the chosen file stays when the dialog comes back with an error.
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control", "accept": ".yml,.yaml,.zip", "hx-preserve": "true"}
        ),
        error_messages={"required": "Pick a .clab.yml file or a zip."},
    )

    def clean_file(self):
        """Accept a small YAML text file, or a zip of a topology and its files."""
        upload = self.cleaned_data["file"]
        self.cleaned_data["files"] = None
        if upload.name.lower().endswith(".zip"):
            if upload.size > MAX_ZIP_BYTES:
                raise forms.ValidationError(
                    f"The zip is larger than {MAX_ZIP_BYTES // (1024 * 1024)} MB."
                )
            try:
                files = read_clab_zip(upload.read())
            except FileRefused as exc:
                raise forms.ValidationError(str(exc)) from None
            self.cleaned_data["files"] = files
            self.cleaned_data["text"] = files.text
            return upload
        if not upload.name.lower().endswith((".yml", ".yaml")):
            raise forms.ValidationError("Pick a .clab.yml file or a zip.")
        if upload.size > IMPORT_MAX_BYTES:
            raise forms.ValidationError("The file is larger than 1 MB.")
        try:
            self.cleaned_data["text"] = upload.read().decode("utf-8")
        except UnicodeDecodeError:
            raise forms.ValidationError("The file is not UTF-8 text.") from None
        return upload


class LabImportForm(ClabFileForm):
    """Import dialog: a ``.clab.yml`` or a zip, the host and the name of the new lab.

    A zip holds the topology file and the files it names (``read_clab_zip``), the layout of
    Export: ``cleaned_data["files"]`` then reads the ``startup-config`` files.

    The name is optional: empty, the lab takes the ``name:`` of the file; typed, it replaces
    it, so a name already used on the host is fixed without editing the file.
    """

    name = forms.CharField(
        label="Lab name",
        required=False,
        max_length=Lab._meta.get_field("name").max_length,
        widget=forms.TextInput(attrs=_MONO),
    )
    host = HostChoiceField(
        queryset=Host.objects.none(),
        widget=AdvancedSelect(search="Search a host..."),
        error_messages={"required": "Pick a host.", "invalid_choice": "Pick a host."},
    )
    mgmt_network = forms.ChoiceField(
        label="Management network",
        initial=FROM_FILE,
        required=False,
        widget=AdvancedSelect(search="Search a network..."),
        error_messages={"invalid_choice": "Pick isolated or an external network of the host."},
    )
    replace = forms.ModelChoiceField(
        label="Replace a lab",
        queryset=Lab.objects.none(),
        required=False,
        empty_label="No: create a new lab",
        widget=AdvancedSelect(search="Search a lab..."),
        error_messages={"invalid_choice": "Pick a draft, stopped or running lab you can edit."},
    )

    def __init__(self, *args, user=None, **kwargs) -> None:
        """Offer only the hosts that accept a new lab, and their external networks; the labs
        the file may replace are those ``user`` can edit in a state that takes a file
        (``importing.IMPORTABLE``: a running one for its forwards and configurations only)."""
        super().__init__(*args, **kwargs)
        if user is not None:
            from apps.labs.services.access import writable_lab_ids
            from apps.labs.services.importing import IMPORTABLE

            labs = Lab.objects.filter(state__in=IMPORTABLE)
            self.fields["replace"].queryset = labs.filter(
                pk__in=writable_lab_ids(user, labs)
            ).order_by("name")
        self.fields["host"].required = False
        self.fields["host"].queryset = open_hosts(user)
        self.fields["mgmt_network"].choices = network_choices(
            self.fields["host"].queryset, from_file=True
        )

    def clean(self) -> dict:
        """A host for a new lab; the management network checked against it. A lab
        replaced keeps its host and network."""
        cleaned = super().clean()
        if cleaned.get("replace") is not None:
            cleaned["mgmt_network"] = FROM_FILE
            cleaned["external_network"] = None
            return cleaned
        if cleaned.get("host") is None and "host" not in self.errors:
            self.add_error("host", "Pick a host.")
        cleaned["mgmt_network"] = cleaned.get("mgmt_network") or FROM_FILE
        cleaned["external_network"] = clean_network(
            self, cleaned.get("host"), cleaned["mgmt_network"]
        )
        return cleaned

    @property
    def has_networks(self) -> bool:
        """True when a host offers an external network: the dialog shows the choice."""
        return len(self.fields["mgmt_network"].choices) > 2

    def add_error(self, field, error) -> None:
        """Also mark the field when the view adds the error after validation (a taken name)."""
        super().add_error(field, error)
        if field in self.fields:
            attrs = self.fields[field].widget.attrs
            if "is-invalid" not in attrs.get("class", "").split():
                attrs["class"] = f"{attrs.get('class', '')} is-invalid".strip()


class LabSettingsForm(InvalidClassMixin, forms.ModelForm):
    """General settings of the Settings tab.

    The name changes only while the lab is draft or stopped: on a deployed lab the
    field is disabled, and a different name posted anyway is refused with the reason.
    """

    tags = TagsField(
        required=False,
        widget=forms.TextInput(attrs={**_INPUT, "placeholder": "e.g. ospf, training"}),
    )

    class Meta:
        model = Lab
        fields = ["name", "description", "tags", "update_images_at_start"]
        widgets = {
            "name": forms.TextInput(attrs=_MONO),
            "description": forms.Textarea(attrs={**_INPUT, "rows": 2}),
            "update_images_at_start": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, **kwargs) -> None:
        """Lock the name of a deployed lab: containerlab uses it in container names."""
        super().__init__(*args, **kwargs)
        if not self.instance.is_editable:
            self.fields["name"].disabled = True

    def clean(self):
        """Refuse a new name posted for a deployed lab instead of dropping it silently.

        The posted name is stripped first, as the field strips it: ``' evpn-fabric '`` is the
        same name, not a rename.
        """
        cleaned = super().clean()
        posted = self.data.get("name")
        if posted is not None:
            posted = posted.strip()
        if self.fields["name"].disabled and posted is not None and posted != self.instance.name:
            self.add_error("name", rename_refusal(self.instance))
        name = cleaned.get("name")
        if name and self.instance.pk and name != self.instance.name:
            self.check_container_names(name)
        return cleaned

    def check_container_names(self, name: str) -> None:
        """Refuse a name that makes a stack member's container name over 63 characters.

        ``${node:<member>}`` resolves to ``clab-<lab>-<node>``, one DNS label.
        """
        from apps.labs.services.stack_render import container_name
        from apps.labs.services.topology.stacks import MAX_DNS_LABEL

        members = self.instance.nodes.filter(stack__isnull=False).values_list("name", flat=True)
        longest = max(members, key=len, default=None)
        if longest is None:
            return
        full = container_name(name, longest)
        if len(full) > MAX_DNS_LABEL:
            self.add_error(
                "name",
                f"Too long for its stack members: the container of {longest} would be {full}"
                f" ({len(full)} characters), and the other members reach it by that name, a DNS"
                f" label of at most {MAX_DNS_LABEL}. Use at most"
                f" {MAX_DNS_LABEL - len(full) + len(name)} characters.",
            )


class LabNetworkForm(forms.ModelForm):
    """Management network settings, while the lab is stopped: isolated or an
    external network of the host, and the outbound access of an isolated one."""

    mgmt_network = forms.ChoiceField(
        label="Management network",
        required=False,
        widget=AdvancedSelect(search="Search a network..."),
        error_messages={"invalid_choice": "Pick isolated or an external network of the host."},
    )

    class Meta:
        model = Lab
        fields = ["mgmt_outbound"]
        widgets = {"mgmt_outbound": forms.CheckboxInput(attrs={"class": "form-check-input"})}

    def __init__(self, *args, **kwargs) -> None:
        """Offer isolated and the external networks of the host of the lab."""
        super().__init__(*args, **kwargs)
        lab = self.instance
        field = self.fields["mgmt_network"]
        field.choices = [(ISOLATED, "Isolated: own network of the lab, NAT")] + [
            (str(network.pk), network.label)
            for network in HostExternalNetwork.objects.filter(host_id=lab.host_id).order_by(
                "docker_network"
            )
        ]
        field.initial = str(lab.mgmt_external_id) if lab.mgmt_external_id else ISOLATED

    @property
    def has_networks(self) -> bool:
        """True when the host offers an external network (or the lab uses one)."""
        return len(self.fields["mgmt_network"].choices) > 1

    def clean(self) -> dict:
        """Read the network choice; a missing one keeps the current network."""
        cleaned = super().clean()
        value = cleaned.get("mgmt_network")
        if not value:
            cleaned["external_network"] = self.instance.mgmt_external
        else:
            cleaned["external_network"] = clean_network(self, self.instance.host, value)
        return cleaned

    def save(self, commit: bool = True) -> Lab:
        """Point the lab at the chosen network (``external.set_mgmt_network``)."""
        set_mgmt_network(self.instance, self.cleaned_data.get("external_network"))
        return super().save(commit)
