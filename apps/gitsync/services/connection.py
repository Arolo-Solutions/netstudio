"""Server key check and connection test of a linked repository.

On the first SSH use, ``ssh-keyscan`` fills ``host_key`` with the scanned lines as is (on a
port other than 22 they read ``[host]:port <type> <key>``, the only form ssh matches).
Afterwards ssh runs with ``StrictHostKeyChecking=yes`` against them: a changed server key sets
``host_key_pending`` and every Git operation of the lab raises ``GitHostKeyChanged`` until a
user with write access accepts the new key.
"""

import logging
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from django.utils import timezone

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitError, GitHostKeyChanged
from apps.gitsync.services.run import base_env, run_git
from apps.gitsync.services.urls import SSH, parse_url

logger = logging.getLogger(__name__)

#: Seconds ssh-keyscan waits for the server.
KEYSCAN_TIMEOUT = 15


def uses_ssh(remote: GitRemote) -> bool:
    """True when the repository URL of ``remote`` is an SSH one."""
    try:
        return parse_url(remote.url).kind == SSH
    except ValueError:
        return False


def scan_host_key(remote: GitRemote) -> str:
    """Return the known_hosts lines the Git server of ``remote`` shows (``ssh-keyscan``)."""
    target = parse_url(remote.url)
    command = ["ssh-keyscan", "-T", str(KEYSCAN_TIMEOUT), "-p", str(target.port), target.host]
    try:
        result = subprocess.run(
            command,
            env=base_env(),
            capture_output=True,
            text=True,
            timeout=KEYSCAN_TIMEOUT + 5,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GitError(f"The Git server {target.host} did not show its key.") from exc
    lines = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip() and not line.startswith("#")
    ]
    if not lines:
        raise GitError(f"The Git server {target.host}:{target.port} cannot be reached over SSH.")
    return "\n".join(sorted(lines))


def ensure_host_key(remote: GitRemote) -> None:
    """Refuse while a new server key waits for acceptance; scan and keep the key at first use."""
    if remote.host_key_pending:
        raise GitHostKeyChanged()
    if not uses_ssh(remote) or remote.host_key:
        return
    remote.host_key = scan_host_key(remote)
    remote.host_key_at = timezone.now()
    remote.save(update_fields=["host_key", "host_key_at", "updated_at"])
    logger.info("Git (%s): server key kept at first connection", remote.git_label)


def record_changed_host_key(remote: GitRemote) -> None:
    """Keep the new key the server shows as pending, so that a user can accept it."""
    try:
        pending = scan_host_key(remote)
    except GitError:
        pending = ""
    remote.host_key_pending = pending or "unknown"
    remote.last_error = str(GitHostKeyChanged())
    remote.save(update_fields=["host_key_pending", "last_error", "updated_at"])
    logger.warning("Git (%s): the server key changed, operations refused", remote.git_label)


@contextmanager
def checked_host(remote: GitRemote) -> Iterator[None]:
    """Run Git calls of ``remote``: server key ensured before, a changed key recorded."""
    ensure_host_key(remote)
    try:
        yield
    except GitHostKeyChanged:
        if not remote.host_key_pending:
            record_changed_host_key(remote)
        raise


def accept_host_key(remote: GitRemote, user) -> bool:
    """Keep the pending server key in place of the stored one. False when none is pending.

    A pending key that could not be read (``unknown``) is never accepted blind: the server is
    scanned again and ``GitError`` raised, with the key now pending when it could be read, so
    that the user checks its fingerprint before accepting it.
    """
    if not remote.host_key_pending:
        return False
    if remote.host_key_pending == "unknown":
        try:
            pending = scan_host_key(remote)
        except GitError as exc:
            raise GitError(f"The new server key cannot be read: {exc} Try again later.") from exc
        remote.host_key_pending = pending
        remote.save(update_fields=["host_key_pending", "updated_at"])
        raise GitError("The new server key is shown now: check it, then accept it.")
    remote.host_key = remote.host_key_pending
    remote.host_key_pending = ""
    remote.host_key_at = timezone.now()
    remote.last_error = ""
    remote.save(
        update_fields=["host_key", "host_key_pending", "host_key_at", "last_error", "updated_at"]
    )
    logger.info("Git (%s): new server key accepted by %s", remote.git_label, user)
    return True


@dataclass(frozen=True)
class TestResult:
    """Result of ``test_connection``: what the Settings panel shows."""

    ok: bool
    message: str
    can_push: bool | None = None
    branch_found: bool = False


def probe_push(remote: GitRemote) -> bool:
    """Return True when the server accepts a push from the credentials of ``remote``.

    In a scratch repository, an empty commit pushed with ``--dry-run`` to the branch: nothing
    is sent, the server checks write access when receive-pack opens, which works when the
    branch or the whole repository is empty. On an existing branch git then refuses the
    unrelated commit (``[rejected]``): the server did let NetStudio in, so it can push.
    """
    scratch = Path(tempfile.mkdtemp(prefix="ns-probe-"))
    try:
        run_git(remote, ["init", "--quiet", str(scratch)])
        run_git(
            remote,
            [
                "-c",
                "user.name=NetStudio",
                "-c",
                "user.email=netstudio@invalid",
                "commit",
                "--quiet",
                "--allow-empty",
                "--message",
                "NetStudio write access probe",
            ],
            cwd=scratch,
        )
        result = run_git(
            remote,
            [
                "push",
                "--dry-run",
                "--porcelain",
                remote.url,
                f"HEAD:refs/heads/{remote.branch}",
            ],
            cwd=scratch,
            check=False,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if result.returncode == 0:
        return True
    return any(line.startswith("!") and "[rejected]" in line for line in result.stdout.splitlines())


def test_connection(remote: GitRemote) -> TestResult:
    """Check that the repository answers, whether the branch exists and whether NetStudio can
    write; save ``can_push`` and the error, if any."""
    remote.last_test_at = timezone.now()
    try:
        with checked_host(remote):
            heads = run_git(
                remote, ["ls-remote", "--heads", remote.url, f"refs/heads/{remote.branch}"]
            )
            branch_found = bool(heads.stdout.strip())
            can_push = probe_push(remote)
    except GitError as exc:
        remote.can_push = None
        remote.last_error = str(exc)
        remote.save(update_fields=["can_push", "last_test_at", "last_error", "updated_at"])
        return TestResult(False, f"Connection failed: {exc}")
    remote.can_push = can_push
    remote.last_error = ""
    remote.save(update_fields=["can_push", "last_test_at", "last_error", "updated_at"])
    branch = (
        f"branch {remote.branch} found"
        if branch_found
        else f"branch {remote.branch} not found, the first push creates it"
    )
    access = "write access" if can_push else "read only: pull only"
    return TestResult(True, f"Connection OK: {branch}, {access}", can_push, branch_found)
