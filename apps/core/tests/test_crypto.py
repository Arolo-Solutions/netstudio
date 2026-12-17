"""Tests of the secret encryption helpers and ``rotate_encryption_key``."""

from io import StringIO

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings

from apps.catalog.models import Registry
from apps.core import crypto

OLD_KEY = Fernet.generate_key().decode()
NEW_KEY = Fernet.generate_key().decode()


class CryptoTests(SimpleTestCase):
    """Encrypt, decrypt and rotate single values."""

    def test_round_trip(self) -> None:
        """A value comes back unchanged and is not stored in clear."""
        token = crypto.encrypt("s3cret-token")
        self.assertNotIn("s3cret", token)
        self.assertEqual(crypto.decrypt(token), "s3cret-token")

    def test_empty_stays_empty(self) -> None:
        """Empty values are not encrypted."""
        self.assertEqual(crypto.encrypt(""), "")
        self.assertEqual(crypto.decrypt(""), "")

    def test_unknown_key(self) -> None:
        """A value encrypted with a key that is not configured cannot be read."""
        token = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
        with self.assertRaises(crypto.DecryptionError):
            crypto.decrypt(token)

    def test_old_key_still_decrypts(self) -> None:
        """A key moved to FIELD_ENCRYPTION_OLD_KEYS still decrypts; rotate uses the new key."""
        with override_settings(FIELD_ENCRYPTION_KEY=OLD_KEY, FIELD_ENCRYPTION_OLD_KEYS=[]):
            token = crypto.encrypt("value")
        with override_settings(FIELD_ENCRYPTION_KEY=NEW_KEY, FIELD_ENCRYPTION_OLD_KEYS=[OLD_KEY]):
            self.assertEqual(crypto.decrypt(token), "value")
            rotated = crypto.rotate(token)
        with override_settings(FIELD_ENCRYPTION_KEY=NEW_KEY, FIELD_ENCRYPTION_OLD_KEYS=[]):
            self.assertEqual(crypto.decrypt(rotated), "value")
            with self.assertRaises(crypto.DecryptionError):
                crypto.decrypt(token)

    def test_encrypted_fields(self) -> None:
        """The registry secret is found by its ``_encrypted`` suffix."""
        self.assertIn((Registry, "secret_encrypted"), crypto.encrypted_fields())


class RotateCommandTests(TestCase):
    """``manage.py rotate_encryption_key`` re-encrypts every stored secret."""

    def test_rotation(self) -> None:
        """After rotation the secrets decrypt with the new key alone."""
        with override_settings(FIELD_ENCRYPTION_KEY=OLD_KEY, FIELD_ENCRYPTION_OLD_KEYS=[]):
            registry = Registry(name="R", url="r.example.com", auth="token", username="u")
            registry.set_secret("tok")
            registry.save()
        out = StringIO()
        # The shipped data holds a secret too (the FortiGate login, catalog.0005), encrypted
        # with the key of the test settings when the test database was migrated.
        old_keys = [OLD_KEY, settings.FIELD_ENCRYPTION_KEY]
        with override_settings(FIELD_ENCRYPTION_KEY=NEW_KEY, FIELD_ENCRYPTION_OLD_KEYS=old_keys):
            call_command("rotate_encryption_key", stdout=out)
        self.assertIn("catalog.Registry.secret_encrypted: 1 re-encrypted", out.getvalue())
        registry.refresh_from_db()
        with override_settings(FIELD_ENCRYPTION_KEY=NEW_KEY, FIELD_ENCRYPTION_OLD_KEYS=[]):
            self.assertEqual(registry.get_secret(), "tok")

    def test_unknown_key_stops_without_writing(self) -> None:
        """A secret no key decrypts stops the command; nothing is rewritten."""
        with override_settings(FIELD_ENCRYPTION_KEY=OLD_KEY, FIELD_ENCRYPTION_OLD_KEYS=[]):
            registry = Registry(name="R", url="r.example.com", auth="token", username="u")
            registry.set_secret("tok")
            registry.save()
        before = registry.secret_encrypted
        with (
            override_settings(FIELD_ENCRYPTION_KEY=NEW_KEY, FIELD_ENCRYPTION_OLD_KEYS=[]),
            self.assertRaises(CommandError),
        ):
            call_command("rotate_encryption_key", stdout=StringIO())
        registry.refresh_from_db()
        self.assertEqual(registry.secret_encrypted, before)
