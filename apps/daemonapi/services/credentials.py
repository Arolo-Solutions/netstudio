"""Enrollment and daemon authentication.

The daemon id is the host id. The daemon sends ``Authorization: Bearer <daemon-id>.<secret>``;
only the SHA-256 of the secret is stored.
"""

import hmac
import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.daemonapi.payloads import Report
from apps.daemonapi.services.reports import apply_report
from apps.hosts.models import DaemonCredential, EnrollmentToken, Host
from apps.hosts.services import hash_secret

logger = logging.getLogger(__name__)

#: ``last_used_at`` of a credential is written at most this often.
LAST_USED_EVERY = timedelta(minutes=1)


class EnrollmentRefused(Exception):
    """The enrollment token is unknown, used, revoked or expired."""


def enroll(token: str, report: Report) -> tuple[Host, str]:
    """Exchange the enrollment ``token`` for a daemon credential.

    The token is marked used; the host gets a new credential and the report of the daemon.
    Return the host and the secret in clear, sent once to the daemon.

    A token is bound to its host, so a reinstall ("Reinstall daemon") enrolls the same
    host and keeps its history: checks, operations, labs and images. The new secret replaces
    the previous credential, which is revoked at once: the old daemon, if one still runs, gets
    401 at its next call and stops.
    """
    now = timezone.now()
    secret = secrets.token_urlsafe(32)
    with transaction.atomic():
        row = (
            EnrollmentToken.objects.select_for_update()
            .select_related("host")
            .filter(token_hash=hash_secret(token))
            .first()
        )
        if row is None or not row.is_valid(now):
            raise EnrollmentRefused
        row.used_at = now
        row.save(update_fields=["used_at", "updated_at"])
        host = row.host
        previous = DaemonCredential.objects.filter(host=host, revoked_at__isnull=True).first()
        DaemonCredential.objects.update_or_create(
            host=host,
            defaults={
                "secret_hash": hash_secret(secret),
                "issued_at": now,
                "revoked_at": None,
                "last_used_at": now,
            },
        )
        apply_report(host, report, now)
    if previous is not None:
        logger.info(
            "Host %s reinstalled: credential issued %s revoked", host.pk, previous.issued_at
        )
    logger.info("Host %s enrolled with token %s, daemon %s", host.pk, row.pk, report.daemon_version)
    return host, secret


#: Largest host id (a ``bigint`` primary key); a longer id is no host, not a 500.
MAX_HOST_ID = 2**63 - 1


def parse_bearer(authorization: str) -> tuple[int, str] | None:
    """Return ``(host id, secret)`` of a ``Bearer <host-id>.<secret>`` header, or None.

    The host id is ASCII digits (leading zeros dropped) up to ``MAX_HOST_ID``: an id of
    thousands of digits is invalid, never handed to ``int()`` (its 4300-digit limit raised a
    ValueError, a 500).
    """
    scheme, _, credentials = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    daemon_id, _, secret = credentials.strip().partition(".")
    if not (daemon_id.isascii() and daemon_id.isdigit()) or not secret:
        return None
    digits = daemon_id.lstrip("0") or "0"
    if len(digits) > len(str(MAX_HOST_ID)) or int(digits) > MAX_HOST_ID:
        return None
    return int(digits), secret


def authenticate(authorization: str) -> Host | None:
    """Return the host of a valid ``Authorization`` header, or None (answered with 401)."""
    parsed = parse_bearer(authorization)
    if parsed is None:
        return None
    host_id, secret = parsed
    credential = DaemonCredential.objects.select_related("host").filter(host_id=host_id).first()
    if credential is None or credential.revoked_at is not None:
        return None
    if not hmac.compare_digest(credential.secret_hash, hash_secret(secret)):
        return None
    now = timezone.now()
    if credential.last_used_at is None or now - credential.last_used_at >= LAST_USED_EVERY:
        DaemonCredential.objects.filter(pk=credential.pk).update(last_used_at=now, updated_at=now)
    return credential.host
