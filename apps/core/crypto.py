"""Encryption of the secrets stored in the database.

Registry credentials, Git keys and tokens and license files are encrypted with Fernet under
``FIELD_ENCRYPTION_KEY``. Keys listed in ``FIELD_ENCRYPTION_OLD_KEYS`` still decrypt, so that a
key can be rotated: ``manage.py rotate_encryption_key`` re-encrypts every value with the current
key (``MultiFernet.rotate``).

An encrypted value is stored in a ``TextField`` whose name ends with ``_encrypted``; that suffix
is how the rotation command finds them (:func:`encrypted_fields`). Plain text never goes in such
a field, and a decrypted value is never logged or rendered back.
"""

from functools import cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.apps import apps
from django.conf import settings
from django.db import models

ENCRYPTED_SUFFIX = "_encrypted"


class DecryptionError(Exception):
    """The value cannot be decrypted with the configured keys."""


@cache
def _fernet(primary: str, old: tuple[str, ...]) -> MultiFernet:
    """Build the ``MultiFernet`` of ``primary`` then ``old`` keys (cached per key set)."""
    return MultiFernet([Fernet(key.encode()) for key in (primary, *old)])


def get_fernet() -> MultiFernet:
    """Return the ``MultiFernet`` of the configured keys, the current key first."""
    return _fernet(settings.FIELD_ENCRYPTION_KEY, tuple(settings.FIELD_ENCRYPTION_OLD_KEYS))


def encrypt(value: str) -> str:
    """Encrypt ``value`` with the current key; an empty value stays empty."""
    if not value:
        return ""
    return get_fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    """Decrypt ``token`` with any configured key; an empty token gives an empty value."""
    if not token:
        return ""
    try:
        return get_fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise DecryptionError("Value encrypted with an unknown key") from exc


def rotate(token: str) -> str:
    """Re-encrypt ``token`` with the current key; an empty token stays empty."""
    if not token:
        return ""
    try:
        return get_fernet().rotate(token.encode()).decode()
    except InvalidToken as exc:
        raise DecryptionError("Value encrypted with an unknown key") from exc


def encrypted_fields() -> list[tuple[type[models.Model], str]]:
    """Return every ``(model, field name)`` of the project that holds an encrypted value."""
    return [
        (model, field.name)
        for model in apps.get_models()
        if model.__module__.startswith(("apps.", *settings.EDITION.apps))
        for field in model._meta.concrete_fields
        if field.name.endswith(ENCRYPTED_SUFFIX)
    ]
