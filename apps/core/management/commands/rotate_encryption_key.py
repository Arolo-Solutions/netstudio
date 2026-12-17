"""``manage.py rotate_encryption_key``: re-encrypt every stored secret with the current key.

Rotation: move the current key to ``FIELD_ENCRYPTION_OLD_KEYS``, set a new
``FIELD_ENCRYPTION_KEY``, run this command, then remove the old key. Every ``*_encrypted``
field of every model is rewritten in one transaction; a value no configured key can decrypt
stops the command and nothing is written.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.core.crypto import DecryptionError, encrypted_fields, rotate


class Command(BaseCommand):
    """Re-encrypt the ``*_encrypted`` fields with ``FIELD_ENCRYPTION_KEY``."""

    help = "Re-encrypt every stored secret with FIELD_ENCRYPTION_KEY."

    def handle(self, *args, **options) -> None:
        """Rotate each non-empty encrypted value, then report the counts per field."""
        total = 0
        with transaction.atomic():
            for model, field in encrypted_fields():
                rows = model.objects.exclude(**{field: ""}).only("pk", field)
                count = 0
                for row in rows.iterator():
                    try:
                        new_value = rotate(getattr(row, field))
                    except DecryptionError as exc:
                        label = f"{model._meta.label}.{field} of row {row.pk}"
                        raise CommandError(f"{label}: no configured key decrypts it") from exc
                    model.objects.filter(pk=row.pk).update(**{field: new_value})
                    count += 1
                self.stdout.write(f"{model._meta.label}.{field}: {count} re-encrypted")
                total += count
        self.stdout.write(self.style.SUCCESS(f"{total} secrets re-encrypted"))
