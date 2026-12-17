"""Data helpers for the hosts tests."""

from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services import set_role
from apps.hosts.models import DaemonCredential, Host
from apps.hosts.services import hash_secret

HTMX = {"HTTP_HX_REQUEST": "true"}

FACTS = {
    "cpu_count": 32,
    "cpu_percent": 41,
    "memory_total_bytes": 128 * 1024**3,
    "memory_free_bytes": 61 * 1024**3,
    "disk_total_bytes": 1800 * 1024**3,
    "disk_free_bytes": 940 * 1024**3,
    "kernel": "6.8.0",
    "docker_ok": True,
}


def make_user(username: str, role: Role | None = Role.ADMINISTRATOR) -> User:
    """Create a user with ``role`` (no role group when None)."""
    user = User.objects.create_user(username, password="pw")
    if role:
        set_role(user, role)
    return user


def make_host(name: str = "lab-host-1", **fields) -> Host:
    """Create a pending host with sample lab resources."""
    values = {
        "address": f"{name}.example.com",
        "port_range_start": 20000,
        "port_range_end": 29999,
        "mgmt_pool": "172.20.0.0/16",
    }
    values.update(fields)
    return Host.objects.create(name=name, **values)


def enroll(host: Host, daemon_version: str = "0.4.2", seen=None, **facts) -> DaemonCredential:
    """Give ``host`` a daemon credential and a fresh report, as the daemon API will."""
    now = timezone.now()
    credential = DaemonCredential.objects.create(
        host=host, secret_hash=hash_secret(f"secret-{host.pk}"), issued_at=now
    )
    host.last_seen_at = seen or now
    host.daemon_version = daemon_version
    host.docker_version = "28.3.1"
    host.clab_version = "0.81.1"
    host.facts = {**FACTS, **facts}
    host.save()
    host.refresh_status()
    return credential
