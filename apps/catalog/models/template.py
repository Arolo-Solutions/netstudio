"""Templates: what a user drops in a lab as a node.

A template names its images **by reference string** (``repository:tag``), not by ``Image`` row,
so pulling a new copy of an image changes nothing for templates or labs. Its children carry
the defaults proposed when a node is added: allowed images (``TemplateImage``), port forwards
(``TemplatePortForward``), environment variables (``TemplateEnv``) and, for apps only, volumes
(``TemplateVolume``).

A template used by a lab cannot be deleted, only disabled: see
``apps.catalog.services.templates.usage``.
"""

import re
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.text import slugify

from apps.catalog.services import icons
from apps.core import crypto

#: The interface number placeholder of ``if_pattern``.
IF_PLACEHOLDER = "{n}"
#: Upper bound of ``if_max``: no supported kind has more data interfaces.
IF_MAX_LIMIT = 128
_IF_PATTERN = re.compile(r"^[A-Za-z0-9_./:-]*\{n\}[A-Za-z0-9_./:-]*\Z")
#: containerlab kinds whose configuration the daemon does not extract (extraction is only for kinds
#: that support it). Mirrors the rows without ``Extracts`` of ``daemon/internal/configs/kinds.go``,
#: short aliases included; keep both lists in step.
NO_EXTRACTION_KINDS = frozenset({"linux", "generic_vm"})


class TemplateQuerySet(models.QuerySet):
    """Queries on templates."""

    def enabled(self) -> TemplateQuerySet:
        """Templates shown in the studio palette."""
        return self.filter(enabled=True)


class Template(models.Model):
    """A template: category, containerlab kind, images, interfaces and node defaults."""

    class Category(models.TextChoices):
        """Group of the studio palette."""

        ROUTER = "router", "Router"
        FIREWALL = "firewall", "Firewall"
        APP = "app", "App"

    class Kind(models.TextChoices):
        """containerlab kinds offered in the form."""

        NOKIA_SRLINUX = "nokia_srlinux", "nokia_srlinux"
        ARISTA_CEOS = "arista_ceos", "arista_ceos"
        CISCO_XRD = "cisco_xrd", "cisco_xrd"
        JUNIPER_CRPD = "juniper_crpd", "juniper_crpd"
        FORTINET_FORTIGATE = "fortinet_fortigate", "fortinet_fortigate"
        PALOALTO_PANOS = "paloalto_panos", "paloalto_panos"
        CISCO_N9KV = "cisco_n9kv", "cisco_n9kv"
        CISCO_C8000V = "cisco_c8000v", "cisco_c8000v"
        IPINFUSION_OCNOS = "ipinfusion_ocnos", "ipinfusion_ocnos"
        MIKROTIK_ROS = "mikrotik_ros", "mikrotik_ros"
        GENERIC_VM = "generic_vm", "generic_vm"
        LINUX = "linux", "linux"

    class NetmapType(models.TextChoices):
        """NetMap.js device type that draws the node.

        The values are NetMap.js identifiers (``src/core/validators.js``), hence the hyphen.
        """

        ROUTER = "router", "router"
        FIREWALL = "firewall", "firewall"
        SERVER = "server", "server"
        SWITCH = "switch", "switch"
        LOAD_BALANCER = "load-balancer", "load-balancer"
        GENERIC = "generic", "generic"

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(
        max_length=100, unique=True, help_text="Set from the name at creation, never changed."
    )
    category = models.CharField(max_length=16, choices=Category.choices)
    vendor = models.CharField(max_length=100)
    netmap_type = models.CharField(
        max_length=32,
        choices=NetmapType.choices,
        default=NetmapType.ROUTER,
        help_text="NetMap.js device type used to draw the node on the map and in the studio.",
    )
    icon_svg = models.TextField(
        blank=True,
        help_text="Custom icon, a clean 40 x 40 SVG made from the uploaded file "
        "(apps.catalog.services.icons); drawn instead of netmap_type when set.",
    )
    kind = models.CharField(max_length=64, choices=Kind.choices, help_text="containerlab kind.")
    default_image = models.CharField(
        max_length=400,
        blank=True,
        help_text="Reference (repository:tag) of an image of the library, not an Image row. "
        "Empty: the template has no image yet (licensed images are not shipped).",
    )
    if_pattern = models.CharField(
        max_length=50, help_text="Data interface naming pattern, {n} is the number: e1-{n}."
    )
    if_start = models.PositiveSmallIntegerField(
        default=1,
        validators=[MaxValueValidator(1)],
        help_text="Number of the first data interface, 0 or 1 (0 for XRd Gi0-0-0-0).",
    )
    if_max = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(IF_MAX_LIMIT)],
        help_text="Maximum number of data interfaces, numbered from if_start.",
    )
    cpu = models.DecimalField(max_digits=5, decimal_places=2, help_text="CPU limit, in vCPU.")
    memory_mb = models.PositiveIntegerField(help_text="Memory limit, in MB.")
    startup_config = models.TextField(
        blank=True,
        help_text="Default startup configuration; {{ node_name }} is replaced by the node name.",
    )
    license_encrypted = models.TextField(
        blank=True, help_text="License file, encrypted with FIELD_ENCRYPTION_KEY."
    )
    license_filename = models.CharField(
        max_length=255, blank=True, help_text="Name of the uploaded license file, for display."
    )
    credentials_hint = models.CharField(
        max_length=200,
        blank=True,
        help_text="Login shown to users when no default credentials are set (free text).",
    )
    clab_type = models.CharField(
        max_length=100,
        blank=True,
        help_text="Default containerlab type: (ixr-d2l, autonomous...); empty: the kind default.",
    )
    console_command = models.CharField(
        max_length=300,
        blank=True,
        help_text="CLI the Console runs in the container of a native kind (docker exec), as "
        "words; empty: the kind default (Cli, sr_cli...). VM-based kinds use their serial "
        "console.",
    )
    credentials_username = models.CharField(
        max_length=100,
        blank=True,
        help_text="Default login, rendered as credentials: and shown to users.",
    )
    credentials_password_encrypted = models.TextField(
        blank=True, help_text="Password of the default login, encrypted."
    )
    config_extraction = models.BooleanField(
        default=True, help_text="Running configuration extracted on demand and at stop."
    )
    allow_any_image = models.BooleanField(
        default=False, help_text="Apps only: users can pick any image of the library."
    )
    enabled = models.BooleanField(
        default=True, help_text="Disabled templates no longer appear in the studio palette."
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_templates",
        help_text="Last user who saved the template.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TemplateQuerySet.as_manager()

    class Meta:
        db_table = "templates"
        verbose_name = "template"
        verbose_name_plural = "templates"
        ordering = ["category", "name"]
        constraints = [
            models.CheckConstraint(condition=Q(cpu__gt=0), name="catalog_template_cpu_positive"),
            models.CheckConstraint(
                condition=Q(memory_mb__gt=0), name="catalog_template_memory_positive"
            ),
            models.CheckConstraint(
                condition=Q(if_max__gte=1, if_max__lte=IF_MAX_LIMIT),
                name="catalog_template_if_max_range",
            ),
            models.CheckConstraint(
                condition=Q(if_start__lte=1), name="catalog_template_if_start_range"
            ),
            models.CheckConstraint(
                condition=Q(category="app", config_extraction=False)
                | (~Q(category="app") & Q(allow_any_image=False)),
                name="catalog_template_category_options",
            ),
        ]

    def __str__(self) -> str:
        """Return the template name."""
        return self.name

    def save(self, *args, **kwargs) -> None:
        """Set the slug from the name at creation."""
        if not self.slug:
            self.slug = slugify(self.name)[:100]
        super().save(*args, **kwargs)

    def clean(self) -> None:
        """Check the interface pattern and apply the category rules.

        Apps and kinds without extraction (``NO_EXTRACTION_KINDS``) have no configuration
        extraction; only apps can allow any image, and only apps have volumes.
        """
        errors = {}
        if self.if_pattern and not is_valid_if_pattern(self.if_pattern):
            errors["if_pattern"] = (
                "The pattern must contain {n}, the interface number, once. Example: port{n}."
            )
        if not self.supports_extraction:
            self.config_extraction = False
        if self.category != self.Category.APP:
            self.allow_any_image = False
            if self._has_volumes():
                errors["category"] = "Only apps have volumes: remove them or choose App."
        if self.name and not self.slug and not slugify(self.name):
            errors["name"] = "Use at least one letter or digit."
        if errors:
            raise ValidationError(errors)

    @property
    def supports_extraction(self) -> bool:
        """Whether the category and kind allow configuration extraction."""
        return self.category != self.Category.APP and self.kind not in NO_EXTRACTION_KINDS

    def _has_volumes(self) -> bool:
        """True when the template has volumes: those being saved, else the stored ones.

        The template form sets ``pending_volumes`` to the volume rows it is about to save.
        """
        pending = getattr(self, "pending_volumes", None)
        if pending is not None:
            return bool(pending)
        return bool(self.pk) and self.volumes.exists()

    @property
    def map_icon(self) -> str:
        """NetMap icon of the nodes: the custom icon (``tpl-<slug>``) when set, else
        ``netmap_type``."""
        return icons.register_name(self.slug) if self.icon_svg else self.netmap_type

    @property
    def icon_url(self) -> str:
        """``data:`` URI of the custom icon for an ``<img>``, ``""`` without one."""
        return icons.data_uri(self.icon_svg) if self.icon_svg else ""

    @property
    def is_app(self) -> bool:
        """True for the ``app`` category."""
        return self.category == self.Category.APP

    @property
    def keeps_configs(self) -> bool:
        """True when nodes of this template have saved configurations: not an app.

        Every router and firewall keeps versions (upload, Import, Manage, Git) and boots with
        them, whether or not its kind extracts: ``config_extraction`` only says whether
        NetStudio can read the running configuration back.
        """
        return not self.is_app

    @property
    def has_license(self) -> bool:
        """True when a license file is stored."""
        return bool(self.license_encrypted)

    @property
    def cpu_display(self) -> str:
        """CPU limit without trailing zeros: ``2``, ``0.5``."""
        return _plain(Decimal(self.cpu))

    @property
    def memory_gb(self) -> Decimal:
        """Memory limit in GB, rounded to 2 decimals."""
        return (Decimal(self.memory_mb) / 1024).quantize(Decimal("0.01"))

    @property
    def memory_display(self) -> str:
        """Memory limit in GB without trailing zeros: ``4``, ``0.25``."""
        return _plain(self.memory_gb)

    def set_license(self, content: str, filename: str) -> None:
        """Store the license ``content`` encrypted (an empty content removes it)."""
        self.license_encrypted = crypto.encrypt(content)
        self.license_filename = filename if content else ""

    def get_license(self) -> str:
        """Return the decrypted license, for the node start only (never rendered)."""
        return crypto.decrypt(self.license_encrypted)

    @property
    def credentials_password(self) -> str:
        """The password of the default login (lab images ship with it: shown to users)."""
        return crypto.decrypt(self.credentials_password_encrypted)

    @credentials_password.setter
    def credentials_password(self, value: str) -> None:
        """Store the password of the default login encrypted."""
        self.credentials_password_encrypted = crypto.encrypt(value)

    @property
    def login_hint(self) -> str:
        """The login shown to users: ``user / password`` of the credentials, else the hint."""
        if self.credentials_username:
            password = self.credentials_password
            return (
                f"{self.credentials_username} / {password}"
                if password
                else (self.credentials_username)
            )
        return self.credentials_hint

    def interface_name(self, position: int) -> str:
        """Return the name of the data interface at ``position``, 1 to ``if_max``.

        Numbers start at ``if_start``: position 3 is ``e1-3`` with ``e1-{n}`` from 1, and
        ``Gi0-0-0-2`` with ``Gi0-0-0-{n}`` from 0 (containerlab ``cisco_xrd``).
        """
        return self.if_pattern.replace(IF_PLACEHOLDER, str(self.if_start + position - 1))

    def allowed_references(self) -> list[str]:
        """References a user can pick on a node: the default image first, then the others.

        A template without an image yet has none.
        """
        others = [ref for ref in self.images.values_list("reference", flat=True)]
        refs = [self.default_image, *(ref for ref in others if ref != self.default_image)]
        return [ref for ref in refs if ref]


def _plain(value: Decimal) -> str:
    """Return ``value`` without trailing zeros nor exponent (``10``, not ``1E+1``)."""
    return format(value.normalize(), "f")


def is_valid_if_pattern(pattern: str) -> bool:
    """Return True when ``pattern`` contains ``{n}`` once and no space or brace otherwise."""
    return pattern.count(IF_PLACEHOLDER) == 1 and bool(_IF_PATTERN.match(pattern))


#: CLI of the Console of the native kinds, run with docker exec in the
#: container when the template sets none. The VM-based kinds (vrnetlab) have their serial
#: console instead; apps and linux nodes have their shell (the Terminal).
DEFAULT_CONSOLE_COMMANDS = {
    # Privileged level, as the Terminal (which sends enable) lands.
    Template.Kind.ARISTA_CEOS: "Cli -p 15",
    Template.Kind.NOKIA_SRLINUX: "sr_cli",
    Template.Kind.CISCO_XRD: "/pkg/bin/xr_cli.sh",
    Template.Kind.JUNIPER_CRPD: "cli",
}
