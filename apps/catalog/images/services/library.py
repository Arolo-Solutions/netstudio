"""Library and registry figures for the Images page."""

import re
from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import Count, Q, QuerySet, Sum

from apps.catalog.models import Image, Registry

#: Values of the source filter for uploaded and built images; any other value is a registry id.
SOURCE_UPLOAD = "upload"
SOURCE_BUILD = "build"
#: Value of the update filter that keeps images with an update available.
UPDATE_AVAILABLE = "available"


def library_images(search: str = "", source: str = "", update: str = "") -> QuerySet[Image]:
    """Return the live images, filtered like the toolbar of the Library tab."""
    images = Image.objects.listed().select_related("registry", "added_by")
    if search:
        images = images.filter(reference__icontains=search.strip())
    if source == SOURCE_UPLOAD:
        images = images.filter(source=Image.Source.UPLOAD)
    elif source == SOURCE_BUILD:
        images = images.filter(source=Image.Source.BUILD)
    elif source.isdigit():
        images = images.filter(registry_id=int(source))
    if update == UPDATE_AVAILABLE:
        images = images.filter(update_available=True)
    return images.order_by("reference")


def registries_with_counts() -> QuerySet[Registry]:
    """Return the registries with ``live_images``, the number of live images pulled from each.

    Default first, then by name: ``Meta.ordering`` does not apply to an aggregate query.
    """
    return Registry.objects.annotate(
        live_images=Count("images", filter=Q(images__superseded_by__isnull=True))
    ).order_by("-is_default", "name")


def library_stats() -> dict:
    """Return the figures of the KPI row: storage, image counts, updates, registries."""
    live = Image.objects.listed()
    counts = live.aggregate(
        total=Count("id"),
        uploaded=Count("id", filter=Q(source=Image.Source.UPLOAD)),
        built=Count("id", filter=Q(source=Image.Source.BUILD)),
        pulled=Count("id", filter=Q(source=Image.Source.REGISTRY)),
        registries=Count("registry", distinct=True),
        updates=Count("id", filter=Q(update_available=True)),
    )
    # Every stored archive takes space, superseded copies included.
    used = (
        Image.objects.filter(status=Image.Status.READY).aggregate(size=Sum("size_bytes"))["size"]
        or 0
    )
    quota = settings.IMAGE_STORE_QUOTA_GB * 1024**3
    registries = Registry.objects.aggregate(
        total=Count("id"), failing=Count("id", filter=Q(last_test_ok=False))
    )
    return {
        **counts,
        "used_bytes": used,
        "quota_gb": settings.IMAGE_STORE_QUOTA_GB,
        "used_percent": min(100, round(used * 100 / quota)) if quota else 0,
        "registry_total": registries["total"],
        "registry_failing": registries["failing"],
    }


def usage_counts(references: list[str]) -> dict[str, int]:
    """Return, per reference, how many templates and labs name it (the Used by column).

    Same rule as ``update.usage`` (default or allowed image of a template, image of a lab node),
    in three queries for the whole table.
    """
    from apps.catalog.models import Template, TemplateImage
    from apps.labs.models import Node

    templates: dict[str, set[int]] = {reference: set() for reference in references}
    for reference, template in Template.objects.filter(default_image__in=references).values_list(
        "default_image", "pk"
    ):
        templates[reference].add(template)
    for reference, template in TemplateImage.objects.filter(reference__in=references).values_list(
        "reference", "template_id"
    ):
        templates[reference].add(template)
    labs: dict[str, set[int]] = {reference: set() for reference in references}
    for reference, lab in Node.objects.filter(image_reference__in=references).values_list(
        "image_reference", "lab_id"
    ):
        labs[reference].add(lab)
    return {reference: len(templates[reference]) + len(labs[reference]) for reference in references}


def hosts_by_reference(references: list[str]) -> dict[str, list[str]]:
    """Return, per reference, the names of the hosts holding a copy of it (Present on).

    Any copy counts: a host may still run the copy a newer pull replaced.
    """
    from apps.hosts.models import HostImage

    hosts: dict[str, list[str]] = {reference: [] for reference in references}
    rows = (
        HostImage.objects.filter(present=True, image__reference__in=references)
        .values_list("image__reference", "host__name")
        .order_by("host__name")
        .distinct()
    )
    for reference, name in rows:
        if name not in hosts[reference]:
            hosts[reference].append(name)
    return hosts


def hosts_by_copy(images: list[Image]) -> dict[int, tuple[list[str], list[str]]]:
    """Return, per image pk, the hosts holding that copy and those holding only an older one.

    The library shows where an image is present by image id: a host still running the copy a newer
    pull replaced does not hold the new copy (it gets it at the next lab start or by a push),
    so it is listed apart, as holding an older copy.
    """
    from apps.hosts.models import HostImage

    references = {image.reference for image in images}
    rows = (
        HostImage.objects.filter(present=True, image__reference__in=references)
        .values_list("image_id", "image__reference", "host__name")
        .order_by("host__name")
    )
    by_image: dict[int, set[str]] = {}
    by_reference: dict[str, set[str]] = {}
    for image_pk, reference, name in rows:
        by_image.setdefault(image_pk, set()).add(name)
        by_reference.setdefault(reference, set()).add(name)
    result = {}
    for image in images:
        present = by_image.get(image.pk, set())
        older = by_reference.get(image.reference, set()) - present
        result[image.pk] = (sorted(present), sorted(older))
    return result


def with_usage(images: list[Image]) -> list[Image]:
    """Set ``used_by``, ``present_on``, ``older_on`` (host names) and ``build`` on each image.

       ``build`` is the build that made a "Built" image (recipe, commit, vendor file and hash),
       None
    for the others.
    """
    from apps.catalog.models import ImageBuild

    references = sorted({image.reference for image in images})
    used = usage_counts(references)
    hosts = hosts_by_copy(images)
    built = {}
    rows = ImageBuild.objects.filter(
        image__in=[image.pk for image in images if image.source == Image.Source.BUILD]
    ).order_by("created_at")
    for row in rows:
        built[row.image_id] = row
    for image in images:
        image.used_by = used.get(image.reference, 0)
        image.present_on, image.older_on = hosts[image.pk]
        image.build = built.get(image.pk)
    return images


_TAG_PARTS = re.compile(r"(\d+)")


def tag_sort_key(tag: str) -> tuple:
    """Key of a tag in version order: numbers compared as numbers (``7.10`` after ``7.9``).

    Sorted in reverse, a moving tag without digits (``latest``) comes first, then the
    versions from the newest.
    """
    parts = [part for part in _TAG_PARTS.split(tag.lower()) if part]
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in parts)


@dataclass
class RepositoryGroup:
    """The tags of one repository in the Library."""

    repository: str
    #: Its images, newest tag first (``tag_sort_key``, then the date added).
    images: list[Image] = field(default_factory=list)

    @property
    def newest(self) -> Image:
        """The first tag shown: its vendor and OS stand for the group."""
        return self.images[0]

    @property
    def is_group(self) -> bool:
        """True with several tags: one expandable row, then a row per tag."""
        return len(self.images) > 1

    @property
    def size_bytes(self) -> int:
        """Size of the ready tags."""
        return sum(image.size_bytes for image in self.images if image.status == "ready")

    @property
    def used_by(self) -> int:
        """Templates and labs naming one of the tags (a template allowing two counts twice)."""
        return sum(getattr(image, "used_by", 0) for image in self.images)

    @property
    def present_on(self) -> list[str]:
        """Hosts holding a copy of one of the tags."""
        names: set[str] = set()
        for image in self.images:
            names.update(getattr(image, "present_on", []))
            names.update(getattr(image, "older_on", []))
        return sorted(names)

    @property
    def sources(self) -> list[str]:
        """The distinct sources of the tags, in the order of the tags."""
        return list(dict.fromkeys(image.source for image in self.images))

    @property
    def added_at(self):
        """When the last tag was added."""
        return max(image.created_at for image in self.images)

    @property
    def needs_attention(self) -> bool:
        """True when a tag is pulling, failed or has an update: the group opens by itself."""
        return any(
            image.status != "ready" or image.pulling_again or image.update_available
            for image in self.images
        )


def group_by_repository(images: list[Image]) -> list[RepositoryGroup]:
    """Return the images grouped by repository, repositories by name, newest tag first."""
    groups: dict[str, RepositoryGroup] = {}
    for image in images:
        groups.setdefault(image.repository, RepositoryGroup(image.repository)).images.append(image)
    for group in groups.values():
        group.images.sort(key=lambda image: image.created_at, reverse=True)
        group.images.sort(key=lambda image: tag_sort_key(image.tag), reverse=True)
    return [groups[name] for name in sorted(groups, key=str.lower)]
