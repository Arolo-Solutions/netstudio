"""Template form: the "New template" and template pages.

``TemplateForm`` holds the template fields; ``TemplateEditor`` adds the repeated rows
(environment, port forwards, volumes) and saves everything in one transaction.

- Images come from the library, by reference: the choices are the live ready images, plus the
  references the template already names (an image deleted from the library stays selected).
- Memory is typed in GB and stored in MB.
- The startup configuration is typed, or uploaded as a text file that replaces it.
- The license file is uploaded, stored encrypted and never shown back; "Remove"
  drops it.
- A custom icon (SVG, PNG, JPEG, GIF or WebP) is uploaded, cleaned into a small SVG
  (``apps.catalog.services.icons``) and drawn instead of the "Icon" type; "Remove" drops it.
"""

import shlex
from decimal import Decimal

from django import forms
from django.forms.utils import ErrorDict
from django.http import QueryDict
from django.utils.text import slugify

from apps.catalog.forms.rows import (
    EnvRows,
    PortForwardRows,
    ServiceRows,
    VolumeRows,
    flag_service_ports,
)
from apps.catalog.images.services import platform
from apps.catalog.images.services.platform import KIND_PLATFORMS
from apps.catalog.models import Image, Template
from apps.catalog.models.template import NO_EXTRACTION_KINDS
from apps.catalog.services import icons, kind_defaults, template_refill, templates
from apps.core.widgets import AdvancedSelect, AdvancedSelectMultiple

#: Most words of a console command (the daemon refuses more).
MAX_CONSOLE_WORDS = 16

_INPUT = {"class": "form-control", "autocomplete": "off"}
_MONO = {"class": "form-control ns-mono", "autocomplete": "off"}
_SELECT = {"class": "form-select"}
_SELECT_MONO = {"class": "form-select ns-mono"}
_SWITCH = {"class": "form-check-input"}

#: Largest license or startup configuration file accepted, in bytes.
MAX_TEXT_FILE = 256 * 1024

#: Management service proposed on a new template: SSH on 22/tcp for routers and firewalls,
#: ticked on new nodes.
NEW_TEMPLATE_SERVICES = [
    {"service": "ssh", "port": 22, "protocol": "tcp", "default_on": True, "enable": ""}
]

#: Icon, management services and configuration extraction that follow the category picked in
#: the form: SSH for routers and firewalls, none for apps; no extraction for apps.
#: ``apps.catalog.services.template_refill`` moves the icon and services when the category
#: changes, unless the user changed them, and turns extraction off and locks it for a category
#: without extraction. ``""`` is the empty form: the model default icon and the services of a
#: new template.
CATEGORY_DEFAULTS = {
    "": {
        "netmap_type": Template.NetmapType.ROUTER,
        "services": NEW_TEMPLATE_SERVICES,
        "config_extraction": True,
    },
    Template.Category.ROUTER: {
        "netmap_type": Template.NetmapType.ROUTER,
        "services": NEW_TEMPLATE_SERVICES,
        "config_extraction": True,
    },
    Template.Category.FIREWALL: {
        "netmap_type": Template.NetmapType.FIREWALL,
        "services": NEW_TEMPLATE_SERVICES,
        "config_extraction": True,
    },
    Template.Category.APP: {
        "netmap_type": Template.NetmapType.SERVER,
        "services": [],
        "config_extraction": False,
    },
}


def library_references() -> list[str]:
    """References of the live, ready images of the library."""
    return list(
        Image.objects.live()
        .filter(status=Image.Status.READY)
        .order_by("reference")
        .values_list("reference", flat=True)
        .distinct()
    )


def library_platforms() -> dict:
    """Vendor and OS of the live, ready images of the library, by reference."""
    images = list(Image.objects.live().filter(status=Image.Status.READY))
    return {image.reference: image.platform for image in platform.with_platform(images)}


def _read_text_file(upload, label: str) -> str:
    """Return the content of an uploaded text file, or raise a ValidationError."""
    if upload.size > MAX_TEXT_FILE:
        raise forms.ValidationError(f"The {label} is larger than {MAX_TEXT_FILE // 1024} KB.")
    try:
        return upload.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise forms.ValidationError(f"The {label} must be a text file (UTF-8).") from exc


class _ImageOptions:
    """Options carrying the vendor and OS of their image (``data-meta``), for the search."""

    #: Reference -> ``Platform``, set by the form.
    platforms: dict = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        """Add ``data-meta`` ("Cisco · N9Kv") to the option of a known image."""
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        found = self.platforms.get(value)
        if found is not None:
            option["attrs"]["data-meta"] = f"{found.vendor} · {found.os}"
        return option


class ImageSelect(_ImageOptions, AdvancedSelect):
    """The default image select: an advanced select (``apps.core.widgets``)."""


class ImageSelectMultiple(_ImageOptions, AdvancedSelectMultiple):
    """The allowed images select: an advanced select with chips (``apps.core.widgets``)."""


class TemplateForm(forms.ModelForm):
    """Identity, images, interfaces, resources and node defaults of a template."""

    default_image = forms.ChoiceField(
        label="Default image",
        # Empty: the template has no image yet (licensed routers ship without one).
        required=False,
        widget=ImageSelect(attrs=_SELECT_MONO, search="Reference, vendor or OS..."),
    )
    allowed_images = forms.MultipleChoiceField(
        label="Allowed images",
        required=False,
        widget=ImageSelectMultiple(
            attrs={**_SELECT_MONO, "size": 4},
            search="Reference, vendor or OS...",
            placeholder="Add an allowed image",
        ),
    )
    memory_gb = forms.DecimalField(
        label="Memory limit",
        min_value=Decimal("0.01"),
        max_value=Decimal(1024),
        decimal_places=2,
        widget=forms.TextInput(attrs={**_MONO, "inputmode": "decimal"}),
    )
    startup_file = forms.FileField(
        label="Or upload a file",
        required=False,
        widget=forms.ClearableFileInput(attrs={"class": "form-control"}),
    )
    license_file = forms.FileField(
        label="License file",
        required=False,
        widget=forms.ClearableFileInput(attrs={"class": "form-control"}),
    )
    license_remove = forms.BooleanField(
        label="Remove the license",
        required=False,
        widget=forms.CheckboxInput(attrs=_SWITCH),
    )
    icon_file = forms.FileField(
        label="Custom icon",
        required=False,
        widget=forms.ClearableFileInput(
            attrs={
                "class": "form-control",
                "accept": ".svg,.png,.jpg,.jpeg,.gif,.webp,image/svg+xml,image/png,image/jpeg,"
                "image/gif,image/webp",
            }
        ),
    )
    icon_remove = forms.BooleanField(
        label="Remove the custom icon",
        required=False,
        widget=forms.CheckboxInput(attrs=_SWITCH),
    )
    credentials_password = forms.CharField(
        label="Default password",
        required=False,
        max_length=200,
        strip=False,
        widget=forms.TextInput(attrs={**_MONO, "placeholder": "e.g. NokiaSrl1!"}),
    )
    #: When the page was opened: the last save of the template it shows (``updated_at``).
    seen = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = Template
        fields = [
            "name",
            "vendor",
            "category",
            "netmap_type",
            "kind",
            "if_pattern",
            "if_start",
            "if_max",
            "cpu",
            "allow_any_image",
            "startup_config",
            "credentials_hint",
            "clab_type",
            "console_command",
            "credentials_username",
            "config_extraction",
        ]
        labels = {
            "name": "Name",
            "vendor": "Vendor",
            "category": "Category",
            "netmap_type": "Icon",
            "kind": "containerlab kind",
            "if_pattern": "Interface naming pattern",
            "if_start": "First interface number",
            "if_max": "Data interfaces",
            "cpu": "CPU limit",
            "allow_any_image": "Users can pick another image from the library",
            "startup_config": "Startup configuration",
            "credentials_hint": "Login hint",
            "clab_type": "containerlab type",
            "console_command": "Console command",
            "credentials_username": "Default username",
            "config_extraction": "Extract running configuration (on demand and at stop)",
        }
        widgets = {
            "name": forms.TextInput(attrs=_INPUT),
            "vendor": forms.TextInput(attrs=_INPUT),
            "category": forms.Select(attrs=_SELECT),
            "netmap_type": forms.Select(attrs=_SELECT),
            "kind": forms.Select(attrs=_SELECT_MONO),
            "if_pattern": forms.TextInput(attrs={**_MONO, "placeholder": "e.g. e1-{n}"}),
            "if_start": forms.Select(choices=[(0, "0"), (1, "1")], attrs=_SELECT_MONO),
            "if_max": forms.TextInput(attrs={**_MONO, "inputmode": "numeric"}),
            "cpu": forms.TextInput(attrs={**_MONO, "inputmode": "decimal"}),
            "allow_any_image": forms.CheckboxInput(attrs=_SWITCH),
            "startup_config": forms.Textarea(attrs={**_MONO, "rows": 6, "spellcheck": "false"}),
            "credentials_hint": forms.TextInput(
                attrs={**_MONO, "placeholder": "e.g. admin / admin"}
            ),
            "clab_type": forms.TextInput(attrs={**_MONO, "placeholder": "Kind default"}),
            "console_command": forms.TextInput(attrs={**_MONO, "placeholder": "Kind default"}),
            "credentials_username": forms.TextInput(attrs={**_MONO, "placeholder": "e.g. admin"}),
            "config_extraction": forms.CheckboxInput(attrs=_SWITCH),
        }
        error_messages = {
            "name": {"unique": "A template with this name already exists."},
            "if_max": {
                "invalid": "Enter a whole number.",
                "min_value": "At least 1 data interface.",
            },
            "cpu": {"invalid": "Enter a number of vCPU, for example 2 or 0.5."},
        }

    def __init__(self, *args, preview: bool = False, **kwargs) -> None:
        """Offer the library images, plus those the template already names; show GB.

        A ``preview`` form shows the posted values without checking them: the form refilled
        from the kind or the category, not a save.
        """
        super().__init__(*args, **kwargs)
        self.preview = preview
        #: True when extraction shows off and disabled (apps and some kinds).
        self.extraction_locked = False
        template = self.instance
        current = []
        if template.pk:
            current = [template.default_image, *template.images.values_list("reference", flat=True)]
            if not self.is_bound:
                self.initial["default_image"] = template.default_image
                self.initial["allowed_images"] = [
                    ref for ref in current[1:] if ref != template.default_image
                ]
                self.initial["memory_gb"] = template.memory_display
                self.initial["cpu"] = template.cpu_display
                self.initial["credentials_password"] = template.credentials_password
        #: Set by ``clean()`` when the template was saved elsewhere after the page opened.
        self.stale = False
        if template.pk and not self.is_bound:
            self.initial["seen"] = template.updated_at.isoformat()
        library = library_references()
        missing = sorted({ref for ref in current if ref and ref not in library})
        choices = [(ref, ref) for ref in library]
        choices += [(ref, f"{ref} (not in the library)") for ref in missing]
        self.fields["default_image"].choices = [("", "Choose an image"), *choices]
        self.fields["allowed_images"].choices = choices
        platforms = library_platforms()
        self.fields["default_image"].widget.platforms = platforms
        self.fields["allowed_images"].widget.platforms = platforms
        self.library_empty = not library
        self.fields["if_start"].required = False
        if (
            self._shown("category") == Template.Category.APP
            or self._shown("kind") in NO_EXTRACTION_KINDS
        ):
            self._lock_extraction()

    def _shown(self, name: str) -> str:
        """Value of field ``name`` shown by the form: the submitted one, else the template's."""
        if self.is_bound:
            return self.data.get(self.add_prefix(name), "")
        return self.initial.get(name, getattr(self.instance, name))

    def _lock_extraction(self) -> None:
        """Show extraction off and disabled: apps and some kinds have none, the model
        forces it.

        Only the widget is disabled (not the field), so the switch swapped in when the category
        changes (``templates:refill``) is enabled again and its submitted value counts.
        """
        widget = self.fields["config_extraction"].widget
        widget.attrs["disabled"] = True
        widget.check_test = lambda value: False
        self.extraction_locked = True

    def shown_values(self, names) -> dict:
        """The value each field of ``names`` shows, without validating the form."""
        values = {name: self[name].value() for name in names}
        if "config_extraction" in values:
            values["config_extraction"] = not self.extraction_locked and bool(
                values["config_extraction"]
            )
        return {name: "" if value is None else value for name, value in values.items()}

    def full_clean(self) -> None:
        """Validate, then add ``is-invalid`` to the widgets of the fields in error.

        A preview form is not validated: it shows no error.
        """
        if self.preview:
            self._errors = ErrorDict()
            self.cleaned_data = {}
            return
        super().full_clean()
        for name in self.errors:
            self._mark_invalid(name)

    def _mark_invalid(self, name: str) -> None:
        """Add ``is-invalid`` to the widget of field ``name``."""
        if name in self.fields:
            attrs = self.fields[name].widget.attrs
            if "is-invalid" not in attrs.get("class", ""):
                attrs["class"] = f"{attrs.get('class', '')} is-invalid".strip()

    def clean_if_start(self) -> int:
        """Interfaces are numbered from 1 unless the form says 0 (XRd ``Gi0-0-0-0``)."""
        value = self.cleaned_data.get("if_start")
        return 1 if value is None else value

    def clean_name(self) -> str:
        """The name must give a slug, unique in the catalog (set at creation only)."""
        name = self.cleaned_data["name"].strip()
        slug = slugify(name)
        if not slug:
            raise forms.ValidationError("Use at least one letter or digit.")
        if not self.instance.pk and Template.objects.filter(slug=slug).exists():
            raise forms.ValidationError("A template with a similar name already exists.")
        return name

    def clean_console_command(self) -> str:
        """Check the console command reads as at most 16 words (no shell runs it)."""
        command = self.cleaned_data.get("console_command", "").strip()
        if not command:
            return ""
        try:
            words = shlex.split(command)
        except ValueError:
            raise forms.ValidationError("Close the quotes of the command.") from None
        if not words or len(words) > MAX_CONSOLE_WORDS or any(len(w) > 256 for w in words):
            raise forms.ValidationError(
                f"At most {MAX_CONSOLE_WORDS} words of 256 characters at most."
            )
        return command

    def clean_cpu(self) -> Decimal:
        """A positive number of vCPU."""
        cpu = self.cleaned_data["cpu"]
        if cpu is not None and cpu <= 0:
            raise forms.ValidationError("Enter a number of vCPU greater than 0.")
        return cpu

    def clean_startup_file(self):
        """Read an uploaded startup configuration."""
        upload = self.cleaned_data.get("startup_file")
        return _read_text_file(upload, "file") if upload else None

    def clean_license_file(self):
        """Read an uploaded license file."""
        upload = self.cleaned_data.get("license_file")
        if not upload:
            return None
        content = _read_text_file(upload, "license file")
        if not content.strip():
            raise forms.ValidationError("The license file is empty.")
        return content, upload.name[:255]

    def clean_icon_file(self) -> bytes | None:
        """Read an uploaded icon (cleaned in ``clean``, once the slug is known)."""
        upload = self.cleaned_data.get("icon_file")
        if not upload:
            return None
        if upload.size > icons.MAX_ICON_FILE:
            raise forms.ValidationError(
                f"The icon is larger than {icons.MAX_ICON_FILE // 1024} KB."
            )
        return upload.read()

    def _set_icon(self, cleaned: dict) -> None:
        """Store the uploaded icon as a clean SVG, or drop it on "Remove"."""
        template = self.instance
        data = cleaned.get("icon_file")
        if data is not None:
            prefix = template.slug or slugify(cleaned.get("name", "")) or "icon"
            try:
                template.icon_svg = icons.build_icon(data, prefix)
            except icons.IconError as exc:
                self.add_error("icon_file", str(exc))
        elif cleaned.get("icon_remove"):
            template.icon_svg = ""

    def clean(self) -> dict:
        """Copy memory, the startup file, the license and the icon onto the template."""
        cleaned = super().clean()
        template = self.instance
        self._check_not_stale(cleaned.get("seen", ""))
        memory_gb = cleaned.get("memory_gb")
        if memory_gb is not None:
            template.memory_mb = int((memory_gb * 1024).to_integral_value())
        if "default_image" in cleaned:
            template.default_image = cleaned["default_image"] or ""
        if cleaned.get("startup_file") is not None:
            cleaned["startup_config"] = cleaned["startup_file"]
            template.startup_config = cleaned["startup_file"]
        username = (cleaned.get("credentials_username") or "").strip()
        password = cleaned.get("credentials_password") or ""
        if password and not username:
            self.add_error("credentials_username", "Enter the username of the password.")
        template.credentials_password = password if username else ""
        license_file = cleaned.get("license_file")
        if license_file:
            template.set_license(*license_file)
        elif cleaned.get("license_remove"):
            template.set_license("", "")
        self._set_icon(cleaned)
        return cleaned

    def _check_not_stale(self, seen: str) -> None:
        """Refuse a save over a newer one made since the page opened (another tab or user).

        The page then carries the time of that newer save, so saving again replaces it on
        purpose; reloading shows it. A POST without ``seen`` (not from the page) is not checked.
        """
        template = self.instance
        if not template.pk or not seen or seen == template.updated_at.isoformat():
            return
        self.stale = True
        self.data = self.data.copy()
        self.data[self.add_prefix("seen")] = template.updated_at.isoformat()
        self.add_error(None, "The template was saved by someone else after this page opened.")


def _touched(data: QueryDict | None) -> set[str]:
    """The fields the user changed on the page, from the hidden ``touched`` input."""
    if data is None:
        return set()
    return {name for name in data.get("touched", "").split(",") if name}


#: The tabs of the template page and the fields each one shows, in the order of the page.
TEMPLATE_TAB_FIELDS = {
    "general": ("name", "vendor", "category", "netmap_type", "kind", "icon_file", "icon_remove"),
    "image": (
        "default_image",
        "allowed_images",
        "if_pattern",
        "if_max",
        "if_start",
        "cpu",
        "memory_gb",
        "allow_any_image",
    ),
    "access": (
        "credentials_username",
        "credentials_password",
        "credentials_hint",
        "console_command",
    ),
    "config": (
        "startup_config",
        "startup_file",
        "license_file",
        "license_remove",
        "config_extraction",
        "clab_type",
    ),
}
#: The repeated rows each tab shows (``TemplateEditor`` attributes).
TEMPLATE_TAB_ROWS = {"access": ("services", "port_forwards"), "config": ("env", "volumes")}


class TemplateEditor:
    """The template form and its rows, validated and saved together.

    It also carries what the kind and category refill needs (``template_refill``): the values
    of each kind, the fields the user changed (``touched``) and the "kind" marks.
    """

    def __init__(
        self,
        data: QueryDict | None = None,
        files=None,
        instance: Template | None = None,
        preview: bool = False,
    ) -> None:
        """Build the form and the rows, from ``data`` or from ``instance``.

        ``preview``: show ``data`` without validating it (the form refilled from the kind).
        """
        instance = instance or Template()
        self.template = instance
        self.form = TemplateForm(data, files, instance=instance, preview=preview)
        #: What each kind fills (``kind_defaults.form_defaults``), with the library images.
        self.kinds = kind_defaults.form_defaults(
            self.form.fields["default_image"].widget.platforms, KIND_PLATFORMS
        )
        self.touched = _touched(data)
        #: The last kind or category change (``refilled``), ``None`` on a plain page.
        self.refill: template_refill.Refill | None = None
        if instance.pk:
            services = list(
                instance.services.values("service", "port", "protocol", "default_on", "enable")
            )
            forwards = list(instance.port_forwards.values("port", "protocol", "description", "web"))
            env = list(instance.env.values("key", "value"))
            volumes = list(instance.volumes.values("name", "path"))
        else:
            services, forwards, env, volumes = NEW_TEMPLATE_SERVICES, [], [], []
        self.env = EnvRows(data, env)
        self.services = ServiceRows(data, services)
        #: The page posts ``svc_present`` with the service rows: a post without it (a page
        #: older than the services) leaves the stored services as they are.
        self.services_posted = data is None or "svc_present" in data
        self.port_forwards = PortForwardRows(data, forwards)
        self.volumes = VolumeRows(data, volumes)
        if self.volumes.is_bound:
            # Template.clean() checks the volumes being saved, not the stored ones.
            instance.pending_volumes = [row.values for row in self.volumes.rows]

    @classmethod
    def refilled(cls, data: QueryDict, instance: Template | None = None) -> TemplateEditor:
        """The form posted after its kind or category changed, filled from them.

        ``data`` is the whole form, with the previous kind and category (``kind_before``,
        ``category_before``) and the fields the user changed (``touched``). The editor returned
        shows the new values without validating them; ``refill`` says what moved.
        """
        shown = cls(data, instance=instance, preview=True)
        form = shown.form
        names = {name for values in shown.kinds.values() for name in values}
        current = form.shown_values(names | {"category", "netmap_type"})
        kind = data.get("kind", "")
        refill = template_refill.refill(
            kinds=shown.kinds,
            categories={str(key): value for key, value in CATEGORY_DEFAULTS.items()},
            kind_before=data.get("kind_before", kind),
            kind=kind,
            category_before=data.get("category_before", current["category"]),
            current=current,
            services=[row.values for row in shown.services.rows],
            touched=shown.touched,
            is_new=not form.instance.pk,
        )
        filled = data.copy()
        for name, value in refill.values.items():
            if isinstance(value, bool):
                if value:
                    filled[name] = "on"
                else:
                    filled.pop(name, None)
            else:
                filled[name] = str(value)
        if refill.services is not None:
            rows = refill.services
            filled.setlist("svc_service", [row["service"] for row in rows])
            filled.setlist("svc_port", [str(row["port"]) for row in rows])
            filled.setlist("svc_protocol", [row["protocol"] for row in rows])
            filled.setlist("svc_default_on", ["yes" if row["default_on"] else "no" for row in rows])
            filled.setlist("svc_enable", [row["enable"] for row in rows])
        editor = cls(filled, instance=instance, preview=True)
        editor.refill = refill
        return editor

    @property
    def marks(self) -> set[str]:
        """The fields that show a "kind" mark: equal to the kind, not changed by the user."""
        names = set(self.kinds.get(self.kind, {}))
        return template_refill.kind_marks(
            self.kinds, self.kind, self.form.shown_values(names), self.touched
        )

    @property
    def kind(self) -> str:
        """The kind the form shows."""
        return str(self.form.shown_values({"kind"})["kind"])

    @property
    def category(self) -> str:
        """The category the form shows."""
        return str(self.form.shown_values({"category"})["category"])

    @property
    def rowsets(self) -> tuple:
        """The repeated rows of the form."""
        return (self.env, self.services, self.port_forwards, self.volumes)

    def is_valid(self) -> bool:
        """Validate the form and every row; only apps keep volumes."""
        form_ok = self.form.is_valid()
        rows_ok = all([rows.is_valid() for rows in self.rowsets])
        flag_service_ports(self.port_forwards, self.services)
        rows_ok = rows_ok and not self.port_forwards.has_errors
        # The posted value: an error on ``category`` takes it out of ``cleaned_data``.
        category = self.form["category"].value()
        if category in Template.Category.values and category != Template.Category.APP:
            self.volumes.refuse_for(Template.Category(category).label)
        return form_ok and rows_ok and not self.volumes.has_errors

    @property
    def error_count(self) -> int:
        """Number of fields and rows in error, for the callout at the top."""
        count = len(self.form.errors) - self.form.stale
        for rows in self.rowsets:
            count += bool(rows.error) + sum(len(row.errors) for row in rows.rows)
        return count

    @property
    def error_tabs(self) -> list[str]:
        """The tabs of the page that hold an error, in the order of the page: the page marks
        them and opens the first one (as ``StackForm.error_tabs``)."""
        if not self.form.is_bound:
            return []
        errors = self.form.errors
        return [
            tab
            for tab, names in TEMPLATE_TAB_FIELDS.items()
            if any(name in errors for name in names)
            or any(getattr(self, rows).has_errors for rows in TEMPLATE_TAB_ROWS.get(tab, ()))
        ]

    def save(self, user=None) -> Template:
        """Save the template and replace its children (after ``is_valid``)."""
        template = self.form.save(commit=False)
        return templates.save_template(
            template,
            images=self.form.cleaned_data.get("allowed_images", []),
            port_forwards=self.port_forwards.cleaned,
            services=self.services.cleaned if self.services_posted else None,
            env=self.env.cleaned,
            volumes=self.volumes.cleaned,
            user=user,
        )
