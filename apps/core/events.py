"""What people do, told to the edition of this server.

NetStudio alone keeps the operations of the Activity page only. An edition that keeps more names a
function in ``Edition.record_event``: the services call ``record`` after each change of an account,
a right, a lab, a host or the library. Without it, nothing here does anything.
"""

import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass

from django.conf import settings
from django.db import models

from apps.core import crypto
from apps.core.edition import call

#: Texts whose value is never told, only that they changed. Nor is any long text
#: (``TextField``): a configuration holds passwords.
SECRET = re.compile(r"password|secret|token|key|license|hint|command")
#: Fields nobody sets.
IGNORED = {"updated_by", "status", "ssh_public_key", "host_key"}
#: A longer value is told as changed only.
SHOWN_CHARS = 200
SHOWN_LINES = 50

#: A value that changed: its name, before, after.
Change = tuple[str, str, str]


@dataclass(frozen=True)
class Event:
    """Something someone did."""

    # ``lab.shared``; ``operation.<kind>`` for an operation.
    code: str
    # The object, as a sentence would name it: "Lab dc-fabric".
    target: str = ""
    # Who did it; None for the user of the request, if any.
    user: object = None
    # The name typed, when it is no account.
    user_name: str = ""
    changes: tuple[Change, ...] = ()
    refused: bool = False
    # ``user`` is the person signing in, whatever session the browser has already.
    signing_in: bool = False


_signing_in: ContextVar = ContextVar("signing_in", default=None)


@contextmanager
def signing_in(user) -> Iterator[None]:
    """Give to ``user`` what their sign-in changes: their account, its role, its teams."""
    reset = _signing_in.set(user)
    try:
        yield
    finally:
        _signing_in.reset(reset)


def enabled() -> bool:
    """True when the edition keeps the events: to read what only an event needs."""
    return bool(settings.EDITION.record_event)


def record(
    code: str,
    target: str = "",
    *,
    user=None,
    user_name: str = "",
    changes: Iterable[Change] = (),
    refused: bool = False,
) -> None:
    """Tell the edition about an event."""
    if enabled():
        person = _signing_in.get()
        event = Event(
            code,
            target,
            user or person,
            user_name,
            tuple(changes),
            refused,
            signing_in=person is not None or code.startswith("user.signed_"),
        )
        call(settings.EDITION.record_event, event)


def record_lines(code: str, target: str, lines: list[str], *, user=None) -> None:
    """Record an event with one change per line, the first ones when there are many."""
    changes = [("Change", "", line) for line in lines[:SHOWN_LINES]]
    if len(lines) > SHOWN_LINES:
        changes.append(("Change", "", f"and {len(lines) - SHOWN_LINES} more"))
    record(code, target, user=user, changes=changes)


def saved_changes(instance: models.Model, names: Iterable[str] | None = None) -> list[Change]:
    """Return what saving ``instance`` changes: call it before the save. ``names``: the fields to
    look at, by default those that people set. A secret is only told as changed."""
    if not enabled() or instance.pk is None:
        return []
    before = type(instance)._default_manager.filter(pk=instance.pk).first()
    if before is None:
        return []
    fields = [
        field
        for field in instance._meta.concrete_fields
        if (field.name in names if names is not None else _is_set_by_people(field))
    ]
    return [
        _change(field, before, instance)
        for field in fields
        if _value(field, before) != _value(field, instance)
    ]


def _value(field: models.Field, instance: models.Model):
    """Return what to compare: the same secret encrypted again is no change."""
    value = getattr(instance, field.attname)
    if field.name.endswith("_encrypted") and value:
        with suppress(crypto.DecryptionError):
            return crypto.decrypt(value)
    return value


def _is_set_by_people(field: models.Field) -> bool:
    """False for an id, a date, and what NetStudio notes itself."""
    if field.primary_key or not field.editable or field.name in IGNORED:
        return False
    return not isinstance(field, models.DateTimeField)


def _change(field: models.Field, before: models.Model, after: models.Model) -> Change:
    """Return a change of one field."""
    name = str(field.verbose_name).removesuffix(" encrypted")
    name = name[:1].upper() + name[1:]
    secret = isinstance(field, models.CharField) and SECRET.search(field.name)
    if secret or isinstance(field, (models.TextField, models.JSONField)):
        return name, "", "changed"
    texts = [_text(field, item) for item in (before, after)]
    if texts[0] == texts[1] or any(len(text) > SHOWN_CHARS for text in texts):
        return name, "", "changed"
    return name, *texts


def _text(field: models.Field, instance: models.Model) -> str:
    """Return the value of a field as people read it."""
    value = getattr(instance, field.name)
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if field.choices:
        return str(getattr(instance, f"get_{field.name}_display")())
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    # A password or a token in an address, also a password with a "/".
    return re.sub(r"(://[^?#\s]*)[?#]\S*", r"\1", re.sub(r"://\S*@", "://", str(value)))
