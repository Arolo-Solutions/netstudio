"""Forms of the packs (provisioning 2.2): the pack itself and a file upload."""

import json

from django import forms
from django.urls import reverse, reverse_lazy

from apps.catalog.models import Pack, Stack
from apps.catalog.models.pack import MAX_FILE_SIZE
from apps.catalog.services import steps_check
from apps.catalog.services.packs import check_stacks
from apps.catalog.services.step_text import for_editor
from apps.core.widgets import AdvancedSelectMultiple

_INPUT = {"class": "form-control", "autocomplete": "off"}


class PackForm(forms.ModelForm):
    """Name, description and steps (JSON text) of a pack."""

    steps = forms.CharField(
        required=False,
        label="Steps",
        widget=forms.Textarea(
            attrs={
                **_INPUT,
                "rows": 14,
                "class": "form-control ns-mono",
                "spellcheck": "false",
                "data-steps-input": "",
                "data-steps-packs": "steps-packs",
                "data-steps-file-url": reverse_lazy("packs:step-file"),
                "data-steps-args-url": reverse_lazy("packs:step-args"),
                "data-steps-keep-url": reverse_lazy("packs:step-keep"),
                "data-steps-check-url": reverse_lazy("packs:steps-check"),
                "data-steps-catalog": "steps-catalog",
            }
        ),
    )

    for_stacks = forms.ModelMultipleChoiceField(
        queryset=Stack.objects.arolo_first(),
        required=False,
        label="For",
        widget=AdvancedSelectMultiple(placeholder="Add a stack", search="Search a stack..."),
        help_text="The stacks this pack is written for: only they offer it.",
    )

    class Meta:
        model = Pack
        fields = ["name", "description"]
        widgets = {
            "name": forms.TextInput(attrs=_INPUT),
            "description": forms.TextInput(attrs=_INPUT),
        }

    def __init__(self, *args, **kwargs) -> None:
        """Show the stored steps as indented JSON."""
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            # The live check names the files of this pack in the values it offers.
            widget = self.fields["steps"].widget
            widget.attrs["data-steps-check-url"] = (
                f"{reverse('packs:steps-check')}?pack={self.instance.pk}"
            )
        if self.instance.pk and not self.is_bound:
            self.initial["steps"] = json.dumps(for_editor(self.instance.steps))
            self.initial["for_stacks"] = list(self.instance.for_stacks.values_list("pk", flat=True))

    def clean_for_stacks(self):
        """At least one stack, and none taken away while it still applies the pack."""
        stacks = self.cleaned_data.get("for_stacks")
        problems = check_stacks(self.instance, stacks or [])
        if problems:
            raise forms.ValidationError(problems)
        return stacks

    def clean_steps(self) -> list:
        """Parse the JSON text: a list of step objects (an empty text is no step)."""
        steps, error = steps_check.parse(self.cleaned_data.get("steps"))
        if error:
            raise forms.ValidationError(f"Not valid JSON: {error}")
        # A pack is written before the stack that applies it: no member or secret is checked.
        steps, problems = steps_check.problems(steps, commands_first=True)
        if problems:
            raise forms.ValidationError(problems)
        return steps

    def save(self, commit: bool = True) -> Pack:
        """Copy the parsed steps on the pack."""
        pack = super().save(commit=False)
        pack.steps = self.cleaned_data["steps"]
        if commit:
            pack.save()
        return pack


class PackFileForm(forms.Form):
    """Upload a file; ``name`` defaults to the uploaded name, an existing name is replaced."""

    name = forms.CharField(required=False, max_length=200)
    file = forms.FileField()

    def clean_file(self):
        """Refuse a file over 10 MB."""
        upload = self.cleaned_data["file"]
        if upload.size > MAX_FILE_SIZE:
            raise forms.ValidationError("A pack file is at most 10 MB.")
        return upload
