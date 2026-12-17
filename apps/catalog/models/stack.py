"""Stacks: several app containers a user drops in a lab in one go.

A stack (Prelude Collector: the collector and its Postgres) is written by an administrator as
YAML text (``definition``, ``apps.catalog.services.stack_definition``), checked on save and
kept parsed next to the text: ``web``, ``login``, ``secrets`` and ``members``. Dropping it in
the studio creates a ``labs.LabStack`` instance and one node per member.

A stack used by a lab cannot be deleted, only disabled, as a template.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Case, Value, When
from django.utils.text import slugify

#: The default instance name: a node name part, digits are added (``collector1``).
INSTANCE_NAME_VALIDATOR = RegexValidator(
    r"^[a-z][a-z0-9-]{0,26}\Z",
    "Use lower case letters, digits and -, starting with a letter (at most 27: a lab numbers"
    " its instances, collector1).",
    code="invalid_instance_name",
)


#: ``Stack.vendor`` of the products Arolo makes: listed before the others.
AROLO_VENDOR = "Arolo"


class StackQuerySet(models.QuerySet):
    """Queries on stacks."""

    def enabled(self) -> StackQuerySet:
        """Stacks shown in the studio palette."""
        return self.filter(enabled=True)

    def arolo_first(self) -> StackQuerySet:
        """Our own products (vendor Arolo) first, then the others, each group by name."""
        ours = Case(When(vendor=AROLO_VENDOR, then=Value(0)), default=Value(1))
        return self.alias(ours=ours).order_by("ours", "name")


#: The logo of each ``Stack.Logo`` under ``static/`` (``static/VENDORED.md``). Its NetMap
#: icon is ``static/img/netmap/stack-<logo>.svg`` (``icons.BUILTIN_ICONS``).
LOGO_STATIC = {
    "prelude": "img/prelude-logo/prelude-brand-icon-full-color.svg",
    "arolo": "img/arolo-logo/arolo-brand-icon-color.svg",
    "netbox": "img/netbox-logo/netbox-icon.svg",
    "infrahub": "img/infrahub-logo/infrahub-icon.svg",
}


class Stack(models.Model):
    """A stack: its YAML definition and the parsed members."""

    class Logo(models.TextChoices):
        """Logo drawn for an instance of the stack."""

        PRELUDE = "prelude", "Prelude"
        AROLO = "arolo", "Arolo"
        NETBOX = "netbox", "NetBox"
        INFRAHUB = "infrahub", "Infrahub"

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(
        max_length=100, unique=True, help_text="Set from the name at creation, never changed."
    )
    description = models.CharField(max_length=300, blank=True)
    logo = models.CharField(max_length=16, choices=Logo.choices, default=Logo.AROLO)
    vendor = models.CharField(
        max_length=100,
        default="Generic",
        help_text="Who makes the tool, for example Arolo.",
    )
    instance_name = models.CharField(
        max_length=27,
        validators=[INSTANCE_NAME_VALIDATOR],
        help_text="Name of the first instance in a lab, digits added: collector1, collector2.",
    )
    enabled = models.BooleanField(
        default=True, help_text="Disabled stacks no longer appear in the studio palette."
    )
    definition = models.TextField(help_text="YAML definition: web, login, secrets, members.")
    web = models.CharField(
        max_length=30, blank=True, help_text="Member whose port forward is the tool address."
    )
    login = models.JSONField(
        null=True,
        blank=True,
        help_text="Default login of the tool {username, password}: shown to users like a node"
        " login (not a secret).",
    )
    secrets = models.JSONField(
        default=list, blank=True, help_text="Names of the secrets generated per instance."
    )
    members = models.JSONField(
        default=list, blank=True, help_text="Parsed members of the definition, in its order."
    )
    steps = models.JSONField(
        default=list,
        blank=True,
        help_text="Provisioning steps of the tool (wait, exec, http, foreach), run by the daemon"
        " after the first start; the steps of the packs follow.",
    )
    instance_settings = models.JSONField(
        default=list,
        blank=True,
        help_text="Settings of an instance the steps read as ${setting:name}: a list of"
        " {name, label, default}; a user sets them on the instance panel.",
    )
    api = models.JSONField(
        default=dict,
        blank=True,
        help_text="How the daemon reaches the tool API: {url, auth, insecure_tls}.",
    )
    packs = models.ManyToManyField(
        "catalog.Pack",
        through="catalog.StackPack",
        related_name="stacks",
        blank=True,
        help_text="Packs applied after the steps of the stack, in the order of the links.",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_stacks",
        help_text="Last user who saved the stack.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = StackQuerySet.as_manager()

    class Meta:
        db_table = "stacks"
        verbose_name = "stack"
        verbose_name_plural = "stacks"
        ordering = ["name"]

    def __str__(self) -> str:
        """Return the stack name."""
        return self.name

    def save(self, *args, **kwargs) -> None:
        """Set the slug from the name at creation."""
        if not self.slug:
            self.slug = slugify(self.name)[:100]
        super().save(*args, **kwargs)

    def clean(self) -> None:
        """Check the definition and keep it parsed; its warnings go to ``warnings``."""
        from apps.catalog.services.stacks import check_definition

        if self.name and not self.slug and not slugify(self.name):
            raise ValidationError({"name": "Use at least one letter or digit."})
        checked = check_definition(self.definition or "")
        self.warnings = checked.warnings
        if checked.errors:
            raise ValidationError({"definition": checked.errors})
        self.apply(checked.definition)

    def apply(self, definition: dict) -> None:
        """Copy a checked definition (``parse_definition``) onto the parsed fields."""
        self.web = definition["web"]
        self.login = definition["login"]
        self.secrets = definition["secrets"]
        self.members = definition["members"]

    @property
    def member_keys(self) -> list[str]:
        """The member names, in the order of the definition."""
        return [member["key"] for member in self.members]

    def member(self, key: str) -> dict | None:
        """Return the parsed member ``key``, or None."""
        return next((member for member in self.members if member["key"] == key), None)

    @property
    def login_hint(self) -> str:
        """The login shown to users: ``user / password``, "" without one."""
        if not self.login:
            return ""
        password = self.login.get("password")
        return f"{self.login['username']} / {password}" if password else self.login["username"]

    @property
    def logo_static(self) -> str:
        """Path of the logo under ``static/``: the mark of the tool, the Arolo icon by
        default."""
        return LOGO_STATIC.get(self.logo, LOGO_STATIC[self.Logo.AROLO])

    @property
    def map_icon(self) -> str:
        """NetMap icon of a collapsed instance, registered by ``{% template_icons %}``."""
        return f"stack-{self.logo}"
