"""Repository URLs, branches and folders accepted for a lab.

SSH in the scp form (``git@host:group/repo.git``) or as ``ssh://[user@]host[:port]/path``,
HTTPS as ``https://host[:port]/path``. ``file://`` only when ``GIT_ALLOW_FILE_URLS`` is set
(local tests). User info is refused in HTTPS URLs: the token goes through
``GIT_ASKPASS``, never in the URL.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings

SSH = "ssh"
HTTPS = "https"
FILE = "file"

_SCP = re.compile(r"^(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+):(?P<path>[^/].*)\Z")
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+\Z")
_FOLDER = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\Z")


@dataclass(frozen=True)
class RepoUrl:
    """A parsed repository URL: its transport, and for SSH the host and port to scan."""

    kind: str
    host: str = ""
    port: int = 22


def parse_url(url: str) -> RepoUrl:
    """Return the transport, host and port of ``url``; ``ValueError`` with the reason if refused."""
    url = url.strip()
    if not url or url.startswith("-") or any(ch.isspace() for ch in url):
        raise ValueError("Enter an SSH or HTTPS repository URL.")
    if url.startswith("file://"):
        if not settings.GIT_ALLOW_FILE_URLS:
            raise ValueError("Enter an SSH or HTTPS repository URL.")
        return RepoUrl(FILE)
    if "://" not in url:
        match = _SCP.match(url)
        if not match or not _HOST.match(match["host"]):
            raise ValueError("Enter an SSH or HTTPS repository URL.")
        return RepoUrl(SSH, match["host"], 22)
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("The port of the URL is not a number.") from exc
    host = parts.hostname or ""
    if parts.scheme not in (SSH, HTTPS) or not _HOST.match(host) or parts.path in ("", "/"):
        raise ValueError("Enter an SSH or HTTPS repository URL.")
    if parts.scheme == HTTPS:
        if parts.username or parts.password:
            raise ValueError("No user or token in the URL: use the HTTPS token fields.")
        return RepoUrl(HTTPS, host, port or 443)
    if parts.password:
        raise ValueError("No password in the URL.")
    return RepoUrl(SSH, host, port or 22)


def check_branch(branch: str) -> str:
    """Return ``branch`` if Git accepts it as a branch name, else raise ``ValueError``."""
    branch = branch.strip()
    if (
        not branch
        or not _BRANCH.match(branch)
        or branch.startswith(("-", "/", "."))
        or branch.endswith(("/", ".", ".lock"))
        or ".." in branch
        or "//" in branch
        or "/." in branch
    ):
        raise ValueError("Enter a branch name: letters, digits, '.', '_', '-' and '/'.")
    return branch


def check_folder(folder: str) -> str:
    """Return ``folder`` without leading or trailing ``/``, if it is a safe relative path.

    Empty (or ``/``) is the root of the repository: ``""``.
    """
    folder = folder.strip().strip("/")
    if not folder:
        return ""
    if not _FOLDER.match(folder) or any(part in (".", "..") for part in folder.split("/")):
        raise ValueError("Enter a folder inside the repository: letters, digits, '.', '_', '-'.")
    if folder.split("/")[0] == ".git":
        raise ValueError("Enter a folder inside the repository.")
    return folder


def strip_userinfo(text: str) -> str:
    """Remove the user info of every URL in ``text`` (logs, messages)."""
    return re.sub(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s]+@", r"\1", text)


def web_url(url: str) -> str:
    """The web page of the repository at ``url`` (``https://host/group/repo``), "" when ``url``
    is not an SSH or HTTPS URL. An SSH port is dropped (the web answers on 443), user info and
    ``.git`` too."""
    url = url.strip()
    if "://" not in url:
        match = _SCP.match(url)
        if not match or not _HOST.match(match["host"]):
            return ""
        host, path = match["host"], match["path"]
    else:
        parts = urlsplit(url)
        if parts.scheme not in (SSH, HTTPS) or not parts.hostname:
            return ""
        host = parts.hostname
        if parts.scheme == HTTPS and parts.port and parts.port != 443:
            host = f"{host}:{parts.port}"
        path = parts.path
    path = path.strip("/").removesuffix(".git").strip("/")
    return f"https://{host}/{path}" if path else ""


def web_page(url: str, kind: str, *args: str) -> str:
    """A page of the repository at ``url``: ``tree`` (ref, path), ``commit`` (sha) or
    ``compare`` (from, to). GitHub spells them ``/tree/...``, GitLab (any other host)
    ``/-/tree/...``. "" when the repository has no web page."""
    base = web_url(url)
    if not base:
        return ""
    prefix = "" if base.startswith("https://github.com/") else "/-"
    if kind == "compare":
        tail = f"{args[0]}...{args[1]}"
    else:
        tail = "/".join(part.strip("/") for part in args if part)
    return f"{base}{prefix}/{kind}/{tail}"
