"""Reading plain values out of a payload and wrapping text as an upload.

Used by the CRUD services, whose data is a dict whatever the entry point (UI form, JSON body,
MCP arguments)."""

from typing import Any

from django.core.files.uploadedfile import SimpleUploadedFile

from apps.core.errors import BadRequest


def text_arg(data: dict, key: str, default: str = "", *, limit: int | None = None) -> str:
    """Return the string ``data[key]`` (``default`` when missing or null)."""
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise BadRequest(f"{key} must be a string.")
    if limit is not None and len(value) > limit:
        raise BadRequest(f"{key} has {limit} characters at most.")
    return value


def bool_arg(data: dict, key: str, default: bool = False) -> bool:
    """Return the boolean ``data[key]`` (``default`` when missing or null)."""
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise BadRequest(f"{key} must be true or false.")
    return value


def list_arg(data: dict, key: str) -> list[Any] | None:
    """Return the list ``data[key]``, or None when it is missing or null."""
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise BadRequest(f"{key} must be a list.")
    return value


def form_strings(data, fields) -> dict[str, str]:
    """Return the ``fields`` of ``data`` as the values a form posts: a string as is, null as
    empty; a field left out of ``data`` is left out, so a change keeps its value. Another type
    is a ``BadRequest``."""
    values = {}
    for key in fields:
        if key not in data:
            continue
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            raise BadRequest(f"{key} must be a string.")
        values[key] = value or ""
    return values


def refuse_unknown(data, fields, what: str) -> None:
    """Refuse (400) a ``data`` that names something else than ``fields``; ``what`` names the
    object (``A registry``)."""
    unknown = sorted(set(data) - set(fields))
    if unknown:
        raise BadRequest(f"Unknown fields: {', '.join(unknown)}. {what} takes {', '.join(fields)}.")


def as_upload(name: str, content: bytes) -> SimpleUploadedFile:
    """Wrap ``content`` as the file of a form, so the form checks it as an upload."""
    return SimpleUploadedFile(name, content)
