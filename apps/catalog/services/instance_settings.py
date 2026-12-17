"""Settings of a stack instance (provisioning): a value the user chooses per instance.

A stack declares them (``Stack.instance_settings``: a list of ``{name, label, default}``, one
row each in the stack form) and its steps read them as ``${setting:<name>}``, resolved by Django
when the job is built. The user sets them in the Provisioning section of the instance panel
(``LabStack.provision_settings``); a setting without a value takes its default. Example: the AS
number of the BGP peers of the Topology Engine.

A value is put into the text of a step (often the JSON body of a call), so it uses a short
safe alphabet: letters, digits and ``. _ : / @ -``, up to 100 characters. No quote, no space.
"""

import re

#: The name of a setting: lower case letters, digits and ``_``, starting with a letter.
NAME = re.compile(r"^[a-z][a-z0-9_]{0,30}\Z")
#: A value: the safe alphabet, empty allowed (an empty value means the default).
VALUE = re.compile(r"^[A-Za-z0-9._:/@-]{0,100}\Z")
MAX_LABEL = 100


def check_value(value: str) -> str:
    """Return the problem of ``value`` as a setting value, "" when it is fine."""
    if not VALUE.match(value):
        return "Use letters, digits and . _ : / @ - only (at most 100 characters)."
    return ""


def check_setting(name: str, default: str, label: str) -> dict[str, str]:
    """Return the problems of one declared setting, by field (``name``, ``default``, ``label``);
    empty when it is fine. The stack form shows them on its row (a repeated name is the form's)."""
    problems = {}
    if not NAME.match(name):
        problems["name"] = "Lower case letters, digits and _, starting with a letter."
    if problem := check_value(default):
        problems["default"] = problem
    elif not default:
        problems["default"] = "Give a default value."
    if len(label) > MAX_LABEL:
        problems["label"] = f"At most {MAX_LABEL} characters."
    return problems


def declared(name: str, default: str, label: str) -> dict:
    """Return a setting as the stack stores it (the label is the name when left empty)."""
    return {"name": name, "label": label or name, "default": default}


def names(settings: list[dict]) -> set[str]:
    """Return the names a stack declares."""
    return {s["name"] for s in settings or []}
