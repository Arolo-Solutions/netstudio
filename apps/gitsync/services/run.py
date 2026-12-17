"""The one way NetStudio runs ``git``.

Every call runs ``GIT_BIN`` with ``GIT_TIMEOUT``, no prompt, no hooks, no credential helper, no
fsmonitor program and no global or system config. Links of the repository are checked out as
plain files (``core.symlinks=false``): NetStudio writes into the working copy, and a link there
would lead its writes elsewhere on the server. Credentials live only for the call:

- SSH: the private key and the stored known_hosts lines go to 0600 files in a private temporary
  folder, deleted afterwards; ssh runs with ``IdentitiesOnly=yes``, ``StrictHostKeyChecking=yes``
  and no ssh config nor daemon.
- HTTPS: the token is given by a ``GIT_ASKPASS`` script that reads environment variables of the
  subprocess, never in the URL or on the command line.

Commands are logged without secrets (URL user info stripped, temporary paths hidden).
"""

import logging
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import GitError, GitHostKeyChanged
from apps.gitsync.services.urls import strip_userinfo

logger = logging.getLogger(__name__)

#: ssh stderr when the stored server key differs from the one the server shows.
HOST_KEY_CHANGED = "REMOTE HOST IDENTIFICATION HAS CHANGED"
#: ssh stderr when no stored key matches the server (never stored: scan again).
HOST_KEY_UNKNOWN = "Host key verification failed."

_ASKPASS = """#!/bin/sh
# NetStudio GIT_ASKPASS: answers from the environment of the git subprocess.
case "$1" in
    Username*) printf '%s\\n' "$NS_GIT_USERNAME" ;;
    *) printf '%s\\n' "$NS_GIT_TOKEN" ;;
esac
"""

#: Options of every git call: settings of the working copy that would run a program or follow a
#: link are overridden on the command line, which wins over any ``.git/config``.
_SAFE_OPTIONS = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.symlinks=false",
    "-c",
    "credential.helper=",
)

#: Environment variables of the server process that never reach git or ssh.
_DROPPED_ENV = ("SSH_AUTH_SOCK", "SSH_ASKPASS", "GIT_ASKPASS", "GIT_SSH", "GIT_SSH_COMMAND")


class GitCommandError(GitError):
    """A git command exited with an error. ``stderr`` is already scrubbed of secrets."""

    def __init__(self, message: str, stderr: str = "", returncode: int = 0) -> None:
        """Keep the scrubbed ``stderr`` and the exit code for the callers that read them."""
        super().__init__(message)
        self.stderr = stderr
        self.returncode = returncode


def _write_private(path: Path, content: str, mode: int = 0o600) -> None:
    """Write ``content`` to ``path``, readable by the server user only."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as file:
        file.write(content)


def base_env() -> dict[str, str]:
    """Return the environment of every git call: no prompt, no global or system config."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for key in _DROPPED_ENV:
        env.pop(key, None)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "ssh:https:file" if settings.GIT_ALLOW_FILE_URLS else "ssh:https",
            "LC_ALL": "C",
        }
    )
    return env


def ssh_command(key_file: Path | None, known_hosts: Path) -> str:
    """Return the ``GIT_SSH_COMMAND`` with the lab key and the stored server key only."""
    parts = [
        "ssh",
        "-F",
        "/dev/null",
        "-o",
        "BatchMode=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=20",
    ]
    if key_file is not None:
        parts += ["-i", str(key_file), "-o", "IdentitiesOnly=yes"]
    return shlex.join(parts)


@contextmanager
def git_env(remote: GitRemote) -> Iterator[tuple[dict[str, str], list[str]]]:
    """Yield the environment of a git call for ``remote`` and the secrets to scrub.

    Temporary files (key, known_hosts, askpass) live in a 0700 folder removed on exit.
    """
    env = base_env()
    secrets: list[str] = []
    scratch = Path(tempfile.mkdtemp(prefix="ns-git-"))
    try:
        secrets.append(str(scratch))
        known_hosts = scratch / "known_hosts"
        _write_private(known_hosts, remote.host_key + ("\n" if remote.host_key else ""))
        if remote.auth == GitRemote.Auth.SSH_KEY:
            key_file = None
            if remote.has_secret:
                key_file = scratch / "id_ed25519"
                key = remote.get_secret()
                _write_private(key_file, key if key.endswith("\n") else key + "\n")
            env["GIT_SSH_COMMAND"] = ssh_command(key_file, known_hosts)
        else:
            # No key for an HTTPS repository: ssh never offers one (wrong URL for the auth).
            env["GIT_SSH_COMMAND"] = ssh_command(None, known_hosts)
        if remote.auth == GitRemote.Auth.HTTPS_TOKEN:
            askpass = scratch / "askpass.sh"
            _write_private(askpass, _ASKPASS, 0o700)
            token = remote.get_secret()
            env.update(
                {"GIT_ASKPASS": str(askpass), "NS_GIT_USERNAME": remote.username or "oauth2"}
            )
            env["NS_GIT_TOKEN"] = token
            if token:
                secrets.append(token)
        yield env, secrets
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def scrub(text: str, secrets: Sequence[str]) -> str:
    """Return ``text`` without the secrets, temporary paths and URL user info."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return strip_userinfo(text)


def run_git(
    remote: GitRemote,
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
    stdin: bytes | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run ``git <args>`` for ``remote`` and return the completed process.

    ``stdin`` is fed to git; ``text=False`` keeps ``stdout`` as bytes (blob contents).

    Raises ``GitCommandError`` when git exits with an error and ``check`` is set,
    ``GitHostKeyChanged`` when ssh reports a changed server key, ``GitError`` on timeout.
    The returned ``stderr`` and ``stdout`` are scrubbed of secrets.
    """
    command = [settings.GIT_BIN, *_SAFE_OPTIONS, *args]
    with git_env(remote) as (env, secrets):
        if extra_env:
            env.update(extra_env)
        shown = scrub(shlex.join(args), secrets)
        logger.info("git (%s): %s", remote.git_label, shown)
        try:
            result = subprocess.run(
                command,
                cwd=cwd,
                env=env,
                capture_output=True,
                input=stdin,
                stdin=None if stdin is not None else subprocess.DEVNULL,
                timeout=settings.GIT_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("git (%s) timed out: %s", remote.git_label, shown)
            raise GitError(
                f"The Git server did not answer within {settings.GIT_TIMEOUT} s."
            ) from exc
        except OSError as exc:
            raise GitError(f"Cannot run git: {exc.strerror}.") from exc
        result.stderr = scrub(result.stderr.decode(errors="replace"), secrets)
        if text:
            result.stdout = scrub(result.stdout.decode(errors="replace"), secrets)
    if HOST_KEY_CHANGED in result.stderr:
        raise GitHostKeyChanged()
    if check and result.returncode != 0:
        logger.warning(
            "git (%s) exit %s: %s: %s",
            remote.git_label,
            result.returncode,
            shown,
            result.stderr.strip()[-500:],
        )
        writing = bool(args) and args[0] == "push"
        raise GitCommandError(
            explain(result.stderr, writing=writing), result.stderr, result.returncode
        )
    return result


# A 403 on a read (fetch, ls-remote, clone): the credentials are known but may not read.
READ_REFUSED = (
    "Read access refused: the credentials cannot read the repository"
    " (GitLab token: role Reporter or higher, scope read_repository)."
)


def explain(stderr: str, *, writing: bool = False) -> str:
    """Return why a git command failed, in words for the user (no ``remote:`` noise).

    ``writing`` tells a push from a read: a 403 means no write access only on a push.
    """
    text = stderr.lower()
    if not writing and ("error: 403" in text or "not allowed to download" in text):
        return READ_REFUSED
    reasons = (
        (HOST_KEY_UNKNOWN.lower(), "The key of the Git server is not known. Test the connection."),
        (
            "permission denied (publickey",
            "Credentials refused: add the public key of the lab on the repository as a deploy key.",
        ),
        ("authentication failed", "Credentials refused: check the user name and the token."),
        ("access denied", "Credentials refused: check the user name and the token."),
        ("could not read username", "Credentials refused: the repository needs a token."),
        ("not allowed to", "No write access to the repository."),
        # GitLab, read-only deploy key (the next line is ``Could not read from remote``).
        ("does not have write access", "No write access to the repository."),
        ("error: 403", "No write access to the repository."),
        ("could not resolve host", "The Git server cannot be reached (unknown host)."),
        ("connection refused", "The Git server cannot be reached (connection refused)."),
        ("timed out", "The Git server cannot be reached (timeout)."),
        ("network is unreachable", "The Git server cannot be reached."),
        ("repository not found", "Repository not found, or no access to it."),
        ("does not appear to be a git repository", "Repository not found, or no access to it."),
        ("not found", "Repository not found, or no access to it."),
    )
    for needle, message in reasons:
        if needle in text:
            return message
    lines = message_lines(stderr)
    errors = [line for line in lines if line.lower().startswith(("fatal:", "error:"))]
    if errors:
        return errors[-1][:300]
    # A message on several lines (``git add`` outside the sparse checkout): one sentence.
    return " ".join(lines)[:300] if lines else "Git failed with no message."


def message_lines(stderr: str) -> list[str]:
    """Return the lines of ``stderr`` that say what went wrong.

    ``remote:`` lines (server noise) and ``hint:`` lines (advice on git settings the
    user cannot change) are left out.
    """
    return [
        line.strip()
        for line in stderr.splitlines()
        if line.strip() and not line.strip().lower().startswith(("remote:", "hint:"))
    ]
