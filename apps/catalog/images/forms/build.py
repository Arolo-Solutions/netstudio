"""The "Build an image" dialog.

The dialog re-renders its fields while the administrator fills it (``refresh``): the recipes of
the chosen source, the file name the Makefile expects and the target reference from the recipe
table and the version, the checks of the chosen build host for the size of the vendor file.
A value the administrator typed is kept; one NetStudio proposed follows the recipe and the
version (``auto_*`` hidden fields hold what was proposed).
"""

from django import forms
from django.template.defaultfilters import filesizeformat

from apps.catalog.images.services import build as builds
from apps.catalog.images.services.build_sources import makefile_hints
from apps.catalog.images.services.recipes import (
    Recipe,
    check_disk_filename,
    check_version,
    matches_disk,
    recipe_for,
)
from apps.catalog.models import BuildSource, ImageUpload, Registry, Template

_INPUT = {"class": "form-control", "autocomplete": "off"}
_MONO = {"class": "form-control ns-mono", "autocomplete": "off"}
_SELECT = {"class": "form-select"}


class BuildForm(forms.Form):
    """Recipe, vendor file, version, target, build host and the optional last steps."""

    source = forms.ModelChoiceField(
        queryset=BuildSource.objects.none(), widget=forms.Select(attrs=_SELECT), empty_label=None
    )
    recipe = forms.ChoiceField(widget=forms.Select(attrs=_SELECT))
    vendor_upload = forms.ChoiceField(
        label="Vendor file", required=False, widget=forms.Select(attrs=_SELECT)
    )
    uploaded_vendor = forms.IntegerField(required=False, widget=forms.HiddenInput)
    version = forms.CharField(max_length=64, widget=forms.TextInput(attrs=_MONO))
    disk_filename = forms.CharField(
        label="File name expected by the Makefile",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs=_MONO),
    )
    target_reference = forms.CharField(
        label="Image in the library", max_length=400, widget=forms.TextInput(attrs=_MONO)
    )
    host = forms.ModelChoiceField(
        label="Build host",
        queryset=builds.build_hosts(),
        widget=forms.Select(attrs=_SELECT),
        empty_label=None,
    )
    keep_on_host = forms.BooleanField(required=False, label="Keep the image on the build host")
    keep_vendor_file = forms.BooleanField(required=False, label="Keep the vendor file in NetStudio")
    push_registry = forms.ModelChoiceField(
        label="Push to registry",
        queryset=Registry.objects.default_first(),
        required=False,
        widget=forms.Select(attrs=_SELECT),
        empty_label="No push",
    )
    push_reference = forms.CharField(
        label="Reference in the registry",
        max_length=500,
        required=False,
        widget=forms.TextInput(attrs=_MONO),
    )
    update_template = forms.BooleanField(
        required=False, label="Make it the default image of a template"
    )
    template = forms.ModelChoiceField(
        queryset=Template.objects.none(),
        required=False,
        widget=forms.Select(attrs=_SELECT),
        empty_label="Create a template of the kind",
    )
    auto_version = forms.CharField(required=False, widget=forms.HiddenInput)
    auto_disk = forms.CharField(required=False, widget=forms.HiddenInput)
    auto_target = forms.CharField(required=False, widget=forms.HiddenInput)
    auto_push = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs) -> None:
        """Offer the scanned sources, their recipes and the vendor files ready."""
        super().__init__(*args, **kwargs)
        sources = BuildSource.objects.exclude(commit="").order_by("name")
        self.fields["source"].queryset = sources
        self.vendor_files = builds.vendor_files()
        self.fields["vendor_upload"].choices = [("", "Upload a new file...")] + [
            (str(upload.pk), f"{upload.filename} · {filesizeformat(upload.size_bytes)}")
            for upload in self.vendor_files
        ]
        source = self._value_of("source", sources)
        self.chosen_source = source
        self.fields["recipe"].choices = [
            (path, recipe_for(path).label if recipe_for(path).known else path)
            for path in (source.recipes if source else [])
        ]
        recipe = self.recipe_obj
        self.fields["template"].queryset = (
            Template.objects.filter(kind=recipe.kind).order_by("name")
            if recipe and recipe.kind
            else Template.objects.none()
        )

    def _value_of(self, name: str, queryset):
        """The object the bound (or initial) value of ``name`` names, else the first one."""
        raw = self.data.get(name) if self.is_bound else self.initial.get(name)
        chosen = queryset.filter(pk=raw).first() if str(raw or "").isdigit() else None
        return chosen or queryset.first()

    # Values for the template (also while the form is not valid yet).

    @property
    def recipe_obj(self) -> Recipe | None:
        """The recipe chosen, or the first of the source."""
        choices = [value for value, _label in self.fields["recipe"].choices]
        raw = self.data.get("recipe") if self.is_bound else self.initial.get("recipe")
        path = raw if raw in choices else (choices[0] if choices else "")
        return recipe_for(path) if path else None

    @property
    def vendor_obj(self) -> ImageUpload | None:
        """The vendor file chosen (or just uploaded)."""
        values = self.data if self.is_bound else self.initial
        raw = values.get("uploaded_vendor") or values.get("vendor_upload")
        if not str(raw or "").isdigit():
            return None
        return next((u for u in self.vendor_files if u.pk == int(raw)), None)

    @property
    def host_obj(self):
        """The build host chosen, or the first one."""
        return self._value_of("host", self.fields["host"].queryset)

    def refresh(self) -> None:
        """Turn the posted values into the initial values of the re-rendered fields.

        Proposed values (equal to the ``auto_*`` they were proposed as, or empty) follow the
        recipe, the version and the vendor file; typed ones stay.
        """
        data = self.data.copy()
        recipe = self.recipe_obj
        vendor = self.vendor_obj
        if vendor is not None:
            data["vendor_upload"] = str(vendor.pk)
        data["uploaded_vendor"] = ""
        hints = (
            makefile_hints(self.chosen_source, recipe.path)
            if recipe is not None and self.chosen_source is not None
            else None
        )
        if hints is not None:
            # The version make reads from the vendor file name (the Makefile's sed pattern).
            proposed = hints.version(vendor.filename if vendor else "")
            typed = data.get("version", "").strip()
            if not typed or typed == data.get("auto_version"):
                data["version"] = proposed
            data["auto_version"] = proposed
        version = data.get("version", "").strip()
        if recipe is not None:
            disk = recipe.disk_filename(
                version or "<version>", vendor.filename if vendor else "{name}"
            )
            target = builds.default_target(recipe, version, hints.repository if hints else "")
            for field, proposed in (("disk_filename", disk), ("target_reference", target)):
                auto = f"auto_{'disk' if field == 'disk_filename' else 'target'}"
                if not data.get(field) or data.get(field) == data.get(auto):
                    data[field] = proposed
                data[auto] = proposed
        registry = Registry.objects.filter(pk=data.get("push_registry") or 0).first()
        if registry is not None:
            proposed = data.get("target_reference", "")
            if not data.get("push_reference") or data.get("push_reference") == data.get(
                "auto_push"
            ):
                data["push_reference"] = proposed
            data["auto_push"] = proposed
        self.data = data

    def clean_version(self) -> str:
        """An image tag."""
        try:
            return check_version(self.cleaned_data.get("version", ""))
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc

    def clean_disk_filename(self) -> str:
        """A plain file name (``{name}`` keeps the name of the disk image)."""
        value = self.cleaned_data.get("disk_filename", "") or "{name}"
        try:
            return check_disk_filename(value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc

    @property
    def template_obj(self):
        """The template chosen, else the first of the kind (None: one is created)."""
        queryset = self.fields["template"].queryset
        values = self.data if self.is_bound else self.initial
        raw = values.get("template")
        chosen = queryset.filter(pk=raw).first() if str(raw or "").isdigit() else None
        return chosen or queryset.first()

    def clean_target_reference(self) -> str:
        """repository:tag."""
        try:
            return builds.check_target(self.cleaned_data.get("target_reference", ""))
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc

    def clean(self) -> dict:
        """The vendor file is ready and fits the recipe; the push has a reference."""
        cleaned = super().clean()
        vendor = self.vendor_obj
        if vendor is None:
            self.add_error("vendor_upload", "Upload the vendor file, or pick one kept.")
        else:
            cleaned["vendor"] = vendor
            recipe = self.recipe_obj
            if recipe is not None and not matches_disk(recipe, vendor.filename):
                self.add_error(
                    "vendor_upload",
                    f"{recipe.label} takes a {recipe.disk_pattern} disk image or the vendor zip.",
                )
        if cleaned.get("update_template") and cleaned.get("template") is None:
            cleaned["template"] = self.template_obj
        if cleaned.get("push_registry") and not cleaned.get("push_reference", "").strip():
            self.add_error("push_reference", "Required to push.")
        return cleaned
