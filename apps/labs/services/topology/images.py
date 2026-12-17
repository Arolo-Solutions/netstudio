"""The images a node can take in the studio: the choices of its Image field.

The studio shows them as they come: per template for a new node (``template_data``) and per
node in the validation ``summary`` (``image_choices``), which knows the image the node uses.
"""

from apps.catalog.images.services.reference import InvalidReference, split_reference
from apps.catalog.models import Image, Template


def library_references() -> list[str]:
    """Return the references of the live, ready images of the library, sorted."""
    rows = Image.objects.live().filter(status=Image.Status.READY).order_by("reference")
    return list(rows.values_list("reference", flat=True))


def repository_of(reference: str) -> str:
    """Return the repository of ``reference``: the reference without its tag (the colon of a
    registry port is not a tag)."""
    try:
        host, path, _tag = split_reference(reference or "")
    except InvalidReference:
        return reference or ""
    return f"{host}/{path}" if host else path


def template_references(template: Template) -> list[str]:
    """Return the default image of ``template`` first, then its other allowed images (none for
    a template without an image yet)."""
    others = (image.reference for image in template.images.all())
    refs = [template.default_image, *(ref for ref in others if ref != template.default_image)]
    return [ref for ref in refs if ref]


def image_choices(current: str | None, template: Template | None, library: list[str]) -> list:
    """Return the images a node of ``template`` using ``current`` can take, in order.

    The template default and allowed images; the whole ``library`` for an app template that
    allows any image; then the other versions of the image the node uses or the template
    names (the library copies of the same repository, other tags: the version of a Collector,
    of a router image); ``current`` first when it is none of them. A node that carries another
    product's image (a stack member on the generic Linux template) keeps the tags of that image
    alone: not the template's images, not the whole library. A template without an image yet
    (a licensed router shipped without one) offers the whole library: the user picks the image
    an administrator uploaded or pulled.
    """
    refs = template_references(template) if template else []
    any_image = bool(template and template.is_app and template.allow_any_image)
    if template and not refs:
        return list(dict.fromkeys([*([current] if current else []), *library]))
    own = {repository_of(ref) for ref in refs if ref}
    if any_image and current and repository_of(current) not in own:
        refs = []
    elif any_image:
        refs = list(dict.fromkeys([*refs, *library]))
    repositories = {repository_of(ref) for ref in [current, *refs] if ref}
    for reference in library:
        if repository_of(reference) in repositories and reference not in refs:
            refs.append(reference)
    if current and current not in refs:
        refs.insert(0, current)
    return refs
