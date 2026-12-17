"""Custom icons of templates: an uploaded SVG or image drawn on the lab map and in the studio.

NetMap.js draws a device from an ``<svg>`` string (``NetMap.registerIcon``) put in the page with
``innerHTML``, so an uploaded icon is turned here into a small, clean SVG, once, at upload:

- an SVG is parsed and rebuilt from an allow-list of drawing elements and attributes (no script,
  no event handler, no ``foreignObject``, no style element, no link outside the icon); its ids
  are prefixed so two icons on one page never share one;
- a PNG, JPEG, GIF or WebP image is wrapped in an SVG ``<image>`` as a ``data:`` URI.

Either way the result is 40 x 40, the size of the built-in NetMap icons, and stored in
``Template.icon_svg``. ``register_name`` is the NetMap icon name of a template.

``builtin_icons`` are the icons NetStudio draws itself (stack logos and member icons), SVG files
of ``static/img/netmap/``.
"""

import base64
import functools
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from django.contrib.staticfiles import finders

#: Largest icon file accepted, in bytes.
MAX_ICON_FILE = 256 * 1024
#: Size of the drawn icon, as the built-in NetMap icons.
ICON_SIZE = 40

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"

#: Raster formats, from their first bytes.
_RASTER = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)

#: SVG elements kept; any other one is dropped with its content.
_ELEMENTS = frozenset(
    {
        "svg", "g", "defs", "symbol", "use", "title", "desc",
        "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
        "text", "tspan", "image",
        "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern",
    }
)  # fmt: skip

#: Attributes kept, on any kept element.
_ATTRIBUTES = frozenset(
    {
        "id", "class", "viewBox", "preserveAspectRatio", "transform", "opacity",
        "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy",
        "width", "height", "d", "points", "pathLength",
        "fill", "fill-opacity", "fill-rule", "clip-rule", "clip-path", "mask",
        "stroke", "stroke-width", "stroke-opacity", "stroke-linecap", "stroke-linejoin",
        "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset",
        "offset", "stop-color", "stop-opacity", "gradientUnits", "gradientTransform",
        "spreadMethod", "patternUnits", "patternContentUnits", "patternTransform",
        "clipPathUnits", "maskUnits", "maskContentUnits",
        "font-family", "font-size", "font-weight", "font-style", "text-anchor",
        "dominant-baseline", "letter-spacing", "dx", "dy", "visibility", "display", "style",
        "href",
    }
)  # fmt: skip

#: Attributes of the root ``<svg>`` that do not pass to its drawing.
_ROOT_ONLY = frozenset(
    {"id", "viewBox", "preserveAspectRatio", "width", "height", "x", "y", "class"}
)

#: Style properties kept in a ``style`` attribute (no ``url()`` outside the icon, no import).
_STYLE_PROPERTY = re.compile(r"^[a-z-]+\Z")
_STYLE_VALUE = re.compile(r"^[#a-zA-Z0-9.,%()\s'\"-]*$")
#: A link inside the icon (``#id``) or an embedded raster image.
_LOCAL_REF = re.compile(r"^#[A-Za-z_][\w.-]*\Z")
_DATA_IMAGE = re.compile(r"^data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=\s]+$")
#: ``url(#id)`` in a paint or reference attribute.
_URL_REF = re.compile(r"url\(\s*['\"]?#([A-Za-z_][\w.-]*)['\"]?\s*\)")
_NUMBER = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*(px)?\s*$")


#: NetMap icons drawn by NetStudio itself, each ``static/img/netmap/<name>.svg``:
#: the logo of a stack for its collapsed instance (``Stack.map_icon``, ``stack-<Stack.logo>``)
#: and the member icons of a stack definition (``stack_definition.MEMBER_ICONS``). The marks of
#: the design book are flattened: a gradient id would clash when several instances are drawn.
BUILTIN_ICONS = (
    "stack-prelude",
    "stack-arolo",
    "stack-netbox",
    "stack-infrahub",
    "stack-database",
    "stack-pc",
)


class IconError(ValueError):
    """The uploaded file is not an icon NetStudio can draw."""


def register_name(slug: str) -> str:
    """NetMap icon name of the custom icon of template ``slug`` (``tpl-<slug>``)."""
    return f"tpl-{slug}"


@functools.cache
def builtin_icons() -> dict[str, str]:
    """The built-in icons, ``{name: "<svg ...>"}``, read once from ``static/``."""
    return {
        name: Path(finders.find(f"img/netmap/{name}.svg")).read_text(encoding="utf-8").strip()
        for name in BUILTIN_ICONS
    }


def build_icon(data: bytes, prefix: str) -> str:
    """Return the clean 40 x 40 SVG of an uploaded icon file, or raise ``IconError``.

    ``prefix`` is put before the ids of an SVG (the template slug), so the icons of two
    templates drawn on one page never share an id.
    """
    if not data:
        raise IconError("The icon file is empty.")
    if len(data) > MAX_ICON_FILE:
        raise IconError(f"The icon is larger than {MAX_ICON_FILE // 1024} KB.")
    mime = _raster_type(data)
    if mime:
        return _wrap_raster(data, mime)
    return _clean_svg(data, prefix)


def data_uri(svg: str) -> str:
    """``data:`` URI of a stored icon, for an ``<img>`` (palette, catalog pages)."""
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def _raster_type(data: bytes) -> str:
    """MIME type of a PNG, JPEG, GIF or WebP file, else ``""``."""
    for magic, mime in _RASTER:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _wrap_raster(data: bytes, mime: str) -> str:
    """An SVG drawing the image, scaled to fit the icon square."""
    encoded = base64.b64encode(data).decode()
    return (
        f'<svg xmlns="{_SVG_NS}" viewBox="0 0 {ICON_SIZE} {ICON_SIZE}" '
        f'width="{ICON_SIZE}" height="{ICON_SIZE}">'
        f'<image href="data:{mime};base64,{encoded}" width="{ICON_SIZE}" height="{ICON_SIZE}" '
        'preserveAspectRatio="xMidYMid meet"/></svg>'
    )


def _clean_svg(data: bytes, prefix: str) -> str:
    """Parse an SVG and rebuild it from the allow-list, ids prefixed, sized 40 x 40."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise IconError("Upload an SVG, PNG, JPEG, GIF or WebP file.") from None
    # No DTD at all: it is where entity expansion and external entities live.
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise IconError("The SVG must not hold a DOCTYPE or entities.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise IconError("Upload an SVG, PNG, JPEG, GIF or WebP file.") from None
    if _local(root.tag) != "svg":
        raise IconError("Upload an SVG, PNG, JPEG, GIF or WebP file.")
    ids = {_local_id(el) for el in root.iter()} - {""}
    rename = {old: f"{prefix}-{old}" for old in ids}
    view_box = _view_box(root)
    body = "".join(_element(child, rename) for child in root)
    if not body:
        raise IconError("The SVG draws nothing.")
    # The paint set on the root (fill="none" stroke="currentColor" of line icons) stays, on a group.
    inherited = [
        attribute
        for key, value in root.attrib.items()
        if key not in _ROOT_ONLY and (attribute := _attribute(key, value, rename))
    ]
    if inherited:
        attrs = "".join(f' {key}="{_escape(value)}"' for key, value in inherited)
        body = f"<g{attrs}>{body}</g>"
    return (
        f'<svg xmlns="{_SVG_NS}" viewBox="{view_box}" width="{ICON_SIZE}" height="{ICON_SIZE}" '
        f'preserveAspectRatio="xMidYMid meet">{body}</svg>'
    )


def _local(tag) -> str:
    """Element name without its namespace; ``""`` for a comment or a processing instruction."""
    if not isinstance(tag, str):
        return ""
    if tag.startswith("{"):
        namespace, _, name = tag[1:].partition("}")
        return name if namespace == _SVG_NS else ""
    return tag


def _local_id(element) -> str:
    """The ``id`` of a kept element, else ``""``."""
    return element.get("id", "") if _local(element.tag) in _ELEMENTS else ""


def _view_box(root) -> str:
    """The viewBox of the SVG, else one made from its width and height, else the icon square."""
    view_box = root.get("viewBox", "")
    numbers = view_box.replace(",", " ").split()
    if len(numbers) == 4 and all(_is_number(n) for n in numbers) and float(numbers[2]) > 0:
        return " ".join(numbers)
    width, height = _NUMBER.match(root.get("width", "")), _NUMBER.match(root.get("height", ""))
    if width and height and float(width.group(1)) > 0 and float(height.group(1)) > 0:
        return f"0 0 {width.group(1)} {height.group(1)}"
    return f"0 0 {ICON_SIZE} {ICON_SIZE}"


def _is_number(value: str) -> bool:
    """True for a decimal number."""
    try:
        float(value)
    except ValueError:
        return False
    return True


def _element(element, rename: dict) -> str:
    """One kept element and its kept children, as SVG text; ``""`` for anything dropped."""
    name = _local(element.tag)
    if name not in _ELEMENTS:
        # A dropped element keeps nothing, not even its tail text (outside a text, it is space).
        return ""
    attributes = []
    for key, value in element.attrib.items():
        attribute = _attribute(key, value, rename)
        if attribute:
            attributes.append(attribute)
    attrs = "".join(f' {key}="{_escape(value)}"' for key, value in attributes)
    inner = _escape(element.text or "") if name in ("text", "tspan", "title", "desc") else ""
    for child in element:
        inner += _element(child, rename)
        if name in ("text", "tspan") and child.tail:
            inner += _escape(child.tail)
    return f"<{name}{attrs}>{inner}</{name}>"


def _attribute(key: str, value: str, rename: dict) -> tuple[str, str] | None:
    """The kept form of one attribute, or ``None`` to drop it."""
    if key.startswith("{"):
        namespace, _, local = key[1:].partition("}")
        if namespace != _XLINK_NS or local != "href":
            return None
        key = "href"
    if key not in _ATTRIBUTES:
        return None
    if key == "id":
        return key, rename.get(value, value)
    if key == "href":
        value = value.strip()
        if _LOCAL_REF.match(value):
            return key, "#" + rename.get(value[1:], value[1:])
        if _DATA_IMAGE.match(value):
            return key, value
        return None
    if key == "style":
        value = _clean_style(value, rename)
        return (key, value) if value else None
    if "url(" in value:
        if re.search(r"url\(\s*['\"]?[^#\s'\"]", value):
            return None
        value = _URL_REF.sub(lambda m: f"url(#{rename.get(m.group(1), m.group(1))})", value)
    return key, value


def _clean_style(style: str, rename: dict) -> str:
    """Keep the plain declarations of a ``style`` attribute; ``url()`` only to an icon id."""
    kept = []
    for declaration in style.split(";"):
        prop, _, value = declaration.partition(":")
        prop, value = prop.strip().lower(), value.strip()
        if not prop or not value or not _STYLE_PROPERTY.match(prop):
            continue
        if "url(" in value:
            if re.search(r"url\(\s*['\"]?[^#\s'\"]", value):
                continue
            value = _URL_REF.sub(lambda m: f"url(#{rename.get(m.group(1), m.group(1))})", value)
        elif not _STYLE_VALUE.match(value):
            continue
        if "expression" in value.lower() or "javascript" in value.lower():
            continue
        kept.append(f"{prop}:{value}")
    return ";".join(kept)


def _escape(value: str) -> str:
    """Escape text or an attribute value for SVG markup."""
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )
