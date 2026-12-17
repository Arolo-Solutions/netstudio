"""Vendor and OS / model of the images.

Shown next to the reference on the Images Library and the host Images tab, with a filter on
each. Per image, the first that applies:

1. the value an administrator set on the image (``Image.vendor``, ``Image.os_model``), field by
   field;
2. the value an administrator set on another tag of the same repository;
3. the containerlab kind of the templates that use or allow the reference (``KIND_PLATFORMS``),
   default image first, then by template name; the ``linux`` kind says nothing of the image;
4. the repository name (``REPOSITORY_PLATFORMS``, vrnetlab and the usual public images);
5. ``linux`` kind: "Linux";
6. "Unknown".
"""

import re
from dataclasses import dataclass

from apps.catalog.models import Image

UNKNOWN = "Unknown"

#: Vendor and OS / model of each containerlab kind NetStudio offers (``Template.Kind``).
KIND_PLATFORMS: dict[str, tuple[str, str]] = {
    "nokia_srlinux": ("Nokia", "SR Linux"),
    "arista_ceos": ("Arista", "cEOS"),
    "cisco_xrd": ("Cisco", "XRd"),
    "juniper_crpd": ("Juniper", "cRPD"),
    "fortinet_fortigate": ("Fortinet", "FortiGate"),
    "paloalto_panos": ("Palo Alto", "PAN-OS"),
    "cisco_n9kv": ("Cisco", "N9Kv"),
    "cisco_c8000v": ("Cisco", "C8000V"),
    "ipinfusion_ocnos": ("IP Infusion", "OcNOS"),
    "mikrotik_ros": ("MikroTik", "RouterOS"),
}
#: The generic container kind: used when nothing more precise is known.
LINUX_KIND = "linux"
LINUX_PLATFORM = ("Linux", "Linux")

#: Known repository names: a pattern searched in the repository path after the registry host
#: (lower case), first match wins. vrnetlab names its images ``vrnetlab/<vendor>_<platform>``.
REPOSITORY_PLATFORMS: tuple[tuple[str, str, str], ...] = (
    # The Prelude applications are Arolo's own: first, so no vendor name inside them wins.
    (r"prelude-collector", "Arolo", "Prelude Collector"),
    (r"prelude-maestro", "Arolo", "Prelude Maestro"),
    (r"prelude-te\b|topology-engine", "Arolo", "Prelude TE"),
    (r"prelude-oneboard", "Arolo", "Prelude OneBoard"),
    (r"prelude-gateway", "Arolo", "Prelude Gateway"),
    (r"prelude", "Arolo", "Prelude"),
    (r"srlinux", "Nokia", "SR Linux"),
    (r"sros|vr-sros|nokia_sros", "Nokia", "SR OS"),
    (r"ceos", "Arista", "cEOS"),
    (r"veos", "Arista", "vEOS"),
    (r"xrd", "Cisco", "XRd"),
    (r"xrv9k", "Cisco", "XRv9k"),
    (r"n9kv|nexus|nxos", "Cisco", "N9Kv"),
    (r"c8000v|cat8000v|cat8kv", "Cisco", "C8000V"),
    (r"csr1000v|csr", "Cisco", "CSR1000v"),
    (r"ocnos", "IP Infusion", "OcNOS"),
    (r"routeros|mikrotik", "MikroTik", "RouterOS"),
    (r"crpd", "Juniper", "cRPD"),
    (r"vjunos-?router", "Juniper", "vJunos-router"),
    (r"vjunos-?switch", "Juniper", "vJunos-switch"),
    (r"vsrx", "Juniper", "vSRX"),
    (r"vmx", "Juniper", "vMX"),
    (r"fortigate|fortios|fortinet", "Fortinet", "FortiGate"),
    (r"pan-?os|paloalto|pa-vm", "Palo Alto", "PAN-OS"),
    (r"network-multitool", "Linux", "Network multitool"),
    (r"nginx", "Linux", "nginx"),
    (r"alpine", "Linux", "Alpine"),
    (r"ubuntu", "Linux", "Ubuntu"),
    (r"debian", "Linux", "Debian"),
)
_REPOSITORY_PATTERNS = tuple(
    (re.compile(pattern), vendor, model) for pattern, vendor, model in REPOSITORY_PLATFORMS
)

#: Where a value came from, for the tooltip of the cell.
SOURCE_IMAGE = "image"
SOURCE_REPOSITORY_TAG = "tag"
SOURCE_TEMPLATE = "template"
SOURCE_NAME = "name"
SOURCE_UNKNOWN = "unknown"
SOURCE_LABELS = {
    SOURCE_IMAGE: "Set on the image by an administrator",
    SOURCE_REPOSITORY_TAG: "Set by an administrator on another tag of the repository",
    SOURCE_TEMPLATE: "From the kind of the template that uses the image",
    SOURCE_NAME: "From the repository name",
    SOURCE_UNKNOWN: "Not known: an administrator can set it on the image",
}


@dataclass(frozen=True)
class Platform:
    """Vendor and OS / model of one image, and where the derived part came from."""

    vendor: str
    os: str
    source: str

    @property
    def is_unknown(self) -> bool:
        """True when neither the vendor nor the OS is known."""
        return self.vendor == UNKNOWN and self.os == UNKNOWN

    @property
    def source_label(self) -> str:
        """Sentence for the tooltip of the cell."""
        return SOURCE_LABELS[self.source]


def from_repository(repository: str) -> tuple[str, str] | None:
    """Return the vendor and OS of a known repository name, or None.

    The registry host (a first part with a dot or a port) is left out, so
    ``registry.arolo-solutions.com/netos/ceos`` matches ``ceos`` and not ``arolo``.
    """
    parts = repository.lower().split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0]):
        parts = parts[1:]
    path = "/".join(parts)
    for pattern, vendor, model in _REPOSITORY_PATTERNS:
        if pattern.search(path):
            return vendor, model
    return None


def _template_kinds(references: set[str]) -> dict[str, list[str]]:
    """Return, per reference, the kinds of the templates using it: default image first."""
    from apps.catalog.models import Template, TemplateImage

    kinds: dict[str, list[str]] = {reference: [] for reference in references}
    for reference, kind in (
        Template.objects.filter(default_image__in=references)
        .order_by("name")
        .values_list("default_image", "kind")
    ):
        kinds[reference].append(kind)
    for reference, kind in (
        TemplateImage.objects.filter(reference__in=references)
        .order_by("template__name")
        .values_list("reference", "template__kind")
    ):
        if kind not in kinds[reference]:
            kinds[reference].append(kind)
    return kinds


def _repository_values(
    repositories: set[str], exclude: int | None = None
) -> dict[str, tuple[str, str]]:
    """Return, per repository, the vendor and OS an administrator set on one of its tags."""
    values: dict[str, tuple[str, str]] = {}
    rows = (
        Image.objects.live()
        .filter(repository__in=repositories)
        .exclude(pk=exclude)
        .exclude(vendor="", os_model="")
        .order_by("-updated_at")
        .values_list("repository", "vendor", "os_model")
    )
    for repository, vendor, os_model in rows:
        old_vendor, old_os = values.get(repository, ("", ""))
        values[repository] = (old_vendor or vendor, old_os or os_model)
    return values


def _derived(image: Image, kinds: list[str], tag_values: tuple[str, str]) -> Platform:
    """The platform of ``image`` without its own values (steps 2 to 6)."""
    if tag_values[0] and tag_values[1]:
        return Platform(tag_values[0], tag_values[1], SOURCE_REPOSITORY_TAG)
    derived: tuple[str, str] | None = None
    source = SOURCE_UNKNOWN
    known = [kind for kind in kinds if kind in KIND_PLATFORMS]
    if known:
        derived, source = KIND_PLATFORMS[known[0]], SOURCE_TEMPLATE
    elif (named := from_repository(image.repository)) is not None:
        derived, source = named, SOURCE_NAME
    elif LINUX_KIND in kinds:
        derived, source = LINUX_PLATFORM, SOURCE_TEMPLATE
    vendor, os_model = derived or (UNKNOWN, UNKNOWN)
    if tag_values[0] or tag_values[1]:
        return Platform(tag_values[0] or vendor, tag_values[1] or os_model, SOURCE_REPOSITORY_TAG)
    return Platform(vendor, os_model, source)


def platforms(images: list[Image]) -> dict[int, Platform]:
    """Return the platform of each image, by pk, in three queries for the whole list."""
    if not images:
        return {}
    kinds = _template_kinds({image.reference for image in images})
    tag_values = _repository_values({image.repository for image in images})
    result = {}
    for image in images:
        derived = _derived(
            image, kinds.get(image.reference, []), tag_values.get(image.repository, ("", ""))
        )
        if image.vendor and image.os_model:
            result[image.pk] = Platform(image.vendor, image.os_model, SOURCE_IMAGE)
        elif image.vendor or image.os_model:
            result[image.pk] = Platform(
                image.vendor or derived.vendor, image.os_model or derived.os, SOURCE_IMAGE
            )
        else:
            result[image.pk] = derived
    return result


def derived(image: Image) -> Platform:
    """What ``image`` would show without its own vendor and OS (the dialog placeholders)."""
    kinds = _template_kinds({image.reference})[image.reference]
    tag_values = _repository_values({image.repository}, exclude=image.pk)
    return _derived(image, kinds, tag_values.get(image.repository, ("", "")))


def with_platform(images: list[Image]) -> list[Image]:
    """Set ``platform`` on each image and return the list."""
    found = platforms(images)
    for image in images:
        image.platform = found[image.pk]
    return images


def platform_choices(images: list[Image]) -> tuple[list[str], list[str]]:
    """Return the vendors and the OS / models of ``images`` (``platform`` set), sorted.

    "Unknown" comes last, so the filter lists the real names first.
    """

    def ordered(values: set[str]) -> list[str]:
        return sorted(values - {UNKNOWN}, key=str.lower) + ([UNKNOWN] if UNKNOWN in values else [])

    return (
        ordered({image.platform.vendor for image in images}),
        ordered({image.platform.os for image in images}),
    )


def filter_platform(images: list[Image], vendor: str = "", os_model: str = "") -> list[Image]:
    """Keep the images (``platform`` set) of ``vendor`` and ``os_model`` (empty: any)."""
    return [
        image
        for image in images
        if (not vendor or image.platform.vendor == vendor)
        and (not os_model or image.platform.os == os_model)
    ]
