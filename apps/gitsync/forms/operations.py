"""Forms of the Git commit and pull dialogs. Their rows are rendered by hand in the dialogs."""

import re

from django import forms

from apps.gitsync.services.commit import MAX_MESSAGE, CommitRow
from apps.gitsync.services.pull import NETSTUDIO, REPOSITORY, RESOLUTIONS
from apps.labs.models import Node, NodeConfig

_SHA = re.compile(r"^[0-9a-f]{40}\Z")


class GitCommitForm(forms.Form):
    """Nodes to commit with their version, message, push after commit.

    One ``node_<id>`` checkbox and one ``version_<id>`` select per router or firewall that has
    a saved version.
    """

    message = forms.CharField(
        max_length=MAX_MESSAGE,
        error_messages={"required": "Enter a commit message."},
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
    )
    push = forms.BooleanField(required=False, initial=True)

    def __init__(
        self,
        *args,
        rows: list[CommitRow],
        can_push: bool = True,
        **kwargs,
    ) -> None:
        """Add the fields of each row that has a saved version.

        ``can_push`` False (the last connection test found read-only access): "Push after
        commit" is unchecked and disabled, a posted value is ignored.
        """
        super().__init__(*args, **kwargs)
        self.rows = rows
        self.can_push = can_push
        if not can_push:
            self.fields["push"].disabled = True
            self.fields["push"].initial = False
            self.initial["push"] = False
        for row in rows:
            if not row.versions:
                continue
            self.fields[f"node_{row.node.pk}"] = forms.BooleanField(
                required=False, initial=row.checked
            )
            self.fields[f"version_{row.node.pk}"] = forms.TypedChoiceField(
                choices=[(config.pk, f"v{config.version}") for config in row.versions],
                coerce=int,
                empty_value=None,
                required=False,
                initial=row.latest.pk,
                error_messages={"invalid_choice": "Pick a saved version of this node."},
            )

    def clean(self) -> dict:
        """A checked node needs a version (no node checked: only the topology and files)."""
        data = super().clean()
        for row in self.rows:
            name = f"version_{row.node.pk}"
            checked = row.versions and data.get(f"node_{row.node.pk}")
            if checked and name not in self.errors and data.get(name) is None:
                self.add_error(name, "Pick a saved version of this node.")
        return data

    @property
    def items(self) -> list[tuple[Node, NodeConfig]]:
        """Return the checked nodes with their chosen version (after validation)."""
        data = getattr(self, "cleaned_data", {})
        chosen = []
        for row in self.rows:
            if not row.versions or not data.get(f"node_{row.node.pk}"):
                continue
            version = data.get(f"version_{row.node.pk}")
            config = next((item for item in row.versions if item.pk == version), None)
            if config is not None:
                chosen.append((row.node, config))
        return chosen

    def row_states(self) -> list[tuple[CommitRow, bool, int | None, list[str]]]:
        """Return each row with its checkbox, selected version and errors, for the dialog."""
        states = []
        for row in self.rows:
            if not row.versions:
                states.append((row, False, None, []))
                continue
            checked = self[f"node_{row.node.pk}"].value()
            selected = self[f"version_{row.node.pk}"].value()
            try:
                selected = int(selected)
            except TypeError, ValueError:
                selected = row.latest.pk
            errors = list(self.errors.get(f"version_{row.node.pk}", [])) if self.is_bound else []
            states.append((row, bool(checked), selected, errors))
        return states


class GitPullForm(forms.Form):
    """The remote head of the preview and a choice per node in conflict.

    ``resolution_<node name>`` is ``netstudio`` or ``repository``; it is required for each
    node of ``conflicts`` (the preview at the time of the post): a missing choice is a field
    error, never a silent "repository".
    """

    expected_remote_head = forms.CharField(max_length=40)

    def __init__(self, *args, conflicts: list[str] | tuple[str, ...] = (), **kwargs) -> None:
        """Add a required choice for each node name of ``conflicts``."""
        super().__init__(*args, **kwargs)
        for name in conflicts:
            message = f"Choose the version of {name} to keep."
            self.fields[f"resolution_{name}"] = forms.ChoiceField(
                choices=[(NETSTUDIO, "NetStudio"), (REPOSITORY, "Repository")],
                error_messages={"required": message, "invalid_choice": message},
            )

    def clean_expected_remote_head(self) -> str:
        """A full commit hash, as the preview gave it."""
        value = self.cleaned_data["expected_remote_head"].strip().lower()
        if not _SHA.match(value):
            raise forms.ValidationError("Open Pull again: the preview is not valid.")
        return value

    def resolutions(self, names: list[str]) -> dict[str, str]:
        """Return the choice of each node of ``names`` found in the posted data."""
        chosen = {}
        for name in names:
            if f"resolution_{name}" in self.cleaned_data:
                chosen[name] = self.cleaned_data[f"resolution_{name}"]
                continue
            value = self.data.get(f"resolution_{name}", REPOSITORY)
            chosen[name] = value if value in RESOLUTIONS else REPOSITORY
        return chosen
