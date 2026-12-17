"""Check MCP tool arguments against the tool ``inputSchema`` before the tool runs.

The subset of JSON Schema the tools use: ``type`` (one or a list of ``string``, ``number``,
``integer``, ``boolean``, ``array``, ``object``, ``null``), ``enum``, ``minimum``,
``maximum``, ``items``, ``properties``, ``required`` and ``additionalProperties`` (false or a
schema). A wrong argument is reported by path (``fields.cpu``) and nothing runs.
"""

from typing import Any


def _is(value: Any, kind: str) -> bool:
    """True when ``value`` is of the JSON type ``kind`` (a boolean is no number)."""
    match kind:
        case "string":
            return isinstance(value, str)
        case "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        case "number":
            return isinstance(value, int | float) and not isinstance(value, bool)
        case "boolean":
            return isinstance(value, bool)
        case "array":
            return isinstance(value, list)
        case "object":
            return isinstance(value, dict)
        case "null":
            return value is None
    return True


def problems(schema: dict, value: Any, path: str = "arguments") -> list[str]:
    """Return what is wrong with ``value`` against ``schema`` (empty when it fits)."""
    found: list[str] = []
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else list(kinds)
        if not any(_is(value, kind) for kind in kinds):
            return [f"{path} must be {' or '.join(kinds)}."]
    if "enum" in schema and value not in schema["enum"]:
        choices = ", ".join("null" if item is None else str(item) for item in schema["enum"])
        return [f"{path} must be one of {choices}."]
    if _is(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            found.append(f"{path} must be at least {schema['minimum']}.")
        if "maximum" in schema and value > schema["maximum"]:
            found.append(f"{path} must be at most {schema['maximum']}.")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            found.extend(problems(schema["items"], item, f"{path}[{index}]"))
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if value.get(key) in (None, ""):
                found.append(f"{_join(path, key)} is required.")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            where = _join(path, key)
            if key in properties:
                found.extend(problems(properties[key], item, where))
            elif extra is False:
                found.append(f"{where} is not an argument of this tool.")
            elif isinstance(extra, dict):
                found.extend(problems(extra, item, where))
    return found


def _join(path: str, key: str) -> str:
    """Return the path of ``key`` inside ``path`` (top-level arguments by their name)."""
    return key if path == "arguments" else f"{path}.{key}"
