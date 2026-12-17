"""Enrollment tokens and daemon secrets: generated here, stored as SHA-256 hashes."""

import hashlib
import logging
import secrets

from django.db import transaction
from django.utils import timezone

from apps.core import events
from apps.hosts.models import EnrollmentToken, Host
from apps.hosts.models.enrollment_token import TOKEN_LIFETIME

logger = logging.getLogger(__name__)

#: Prefix of an enrollment token, so that one is recognised in a pasted command.
TOKEN_PREFIX = "nse_"


def hash_secret(value: str) -> str:
    """Return the SHA-256 hex digest of a token or secret."""
    return hashlib.sha256(value.encode()).hexdigest()


def issue_enrollment_token(host: Host) -> tuple[str, EnrollmentToken]:
    """Create a new enrollment token for ``host`` and revoke the previous active one.

    Return the token in clear, to show once, and its row.
    """
    token = TOKEN_PREFIX + secrets.token_urlsafe(24)
    now = timezone.now()
    with transaction.atomic():
        # Lock the host so that two concurrent requests do not both keep a token.
        Host.objects.select_for_update().filter(pk=host.pk).first()
        revoked = host.enrollment_tokens.filter(used_at__isnull=True, revoked_at__isnull=True)
        revoked.update(revoked_at=now)
        row = EnrollmentToken.objects.create(
            host=host, token_hash=hash_secret(token), expires_at=now + TOKEN_LIFETIME
        )
        events.record("host.token_issued", f"Host {host.name}")
    logger.info("Enrollment token %s issued for host %s", row.pk, host.pk)
    return token, row


def active_enrollment_token(host: Host) -> EnrollmentToken | None:
    """Return the token of ``host`` that can still be used, or None."""
    row = host.enrollment_tokens.filter(used_at__isnull=True, revoked_at__isnull=True).first()
    return row if row and row.is_valid() else None
