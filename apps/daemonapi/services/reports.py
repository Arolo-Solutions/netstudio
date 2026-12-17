"""Applying a daemon report to its host: versions, facts, status, check history."""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.daemonapi.payloads import Report
from apps.hosts.models import Host, HostCheck

logger = logging.getLogger(__name__)

#: A check is kept at least this often, even when nothing changed.
CHECK_EVERY = timedelta(hours=1)


def _check_key(ok: bool, summary: str, facts: dict) -> tuple:
    """Return what makes two checks different: health, message, versions, Docker state.

    Resource figures (CPU, free memory and disk) move on every report and do not count.
    """
    return (
        ok,
        summary,
        facts.get("daemon_version", ""),
        facts.get("docker_version", ""),
        facts.get("clab_version", ""),
        facts.get("docker_ok"),
        facts.get("isolation_ok"),
    )


def _record_check(host: Host, now, requested: bool = False) -> HostCheck | None:
    """Keep a ``HostCheck`` when the report changes something, or once an hour.

    A report someone asked for (``requested``: "Refresh") is always kept, so that the
    check they asked for shows in the history.
    """
    ok = host.status != Host.Status.ERROR
    summary = host.error_message[:255]
    facts = {
        **host.facts,
        "daemon_version": host.daemon_version,
        "docker_version": host.docker_version,
        "clab_version": host.clab_version,
    }
    last = host.checks.order_by("-created_at").first()
    if (
        not requested
        and last is not None
        and now - last.created_at < CHECK_EVERY
        and _check_key(last.ok, last.summary, last.facts) == _check_key(ok, summary, facts)
    ):
        return None
    return HostCheck.objects.create(host=host, ok=ok, summary=summary, facts=facts)


def apply_report(host: Host, report: Report, now=None, *, requested: bool = False) -> None:
    """Store the versions and facts of ``report`` on ``host``, mark it seen, update its status.

    A host in maintenance or with a revoked credential keeps that status (``refresh_status``).
    ``requested``: the report answers a "Refresh" (``host.facts`` job), always kept as a check.
    """
    now = now or timezone.now()
    with transaction.atomic():
        host.daemon_version = report.daemon_version
        host.docker_version = report.docker_version
        host.clab_version = report.clab_version
        host.facts = report.facts
        host.last_seen_at = now
        host.save(
            update_fields=[
                "daemon_version",
                "docker_version",
                "clab_version",
                "facts",
                "last_seen_at",
                "updated_at",
            ]
        )
        if host.refresh_status(now):
            logger.info("Host %s is now %s", host.pk, host.status)
        _record_check(host, now, requested)
