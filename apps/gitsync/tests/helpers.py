"""Test helpers of the gitsync app: local bare repositories (``git init --bare`` in a
temporary folder, ``file://`` URLs), labs with routers and a linked remote."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.test import override_settings

from apps.catalog.tests.helpers import make_template
from apps.gitsync.models import GitRemote
from apps.labs.models import Lab
from apps.labs.tests.helpers import make_app_template, make_host, make_lab, make_node, make_user

_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def git(*args: str, cwd: Path | str | None = None) -> str:
    """Run git as a person working on the repository would (not through ``run_git``)."""
    result = subprocess.run(
        ["git", "-c", "user.name=Jane Doe", "-c", "user.email=jane@example.com", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


class BareRepo:
    """A bare repository in a temporary folder and a clone of it to change its files."""

    def __init__(self, branch: str = "main") -> None:
        """Create the bare repository (empty) and the clone."""
        self.root = Path(tempfile.mkdtemp(prefix="ns-test-git-"))
        self.bare = self.root / "repo.git"
        self.clone = self.root / "clone"
        self.branch = branch
        git("init", "--quiet", "--bare", "--initial-branch", branch, str(self.bare))
        git("clone", "--quiet", self.url, str(self.clone))
        git("checkout", "--quiet", "-B", branch, cwd=self.clone)

    @property
    def url(self) -> str:
        """Return the ``file://`` URL of the bare repository."""
        return f"file://{self.bare}"

    def commit(self, files: dict[str, bytes | str | None], message: str = "change") -> str:
        """Write (or delete, for None) ``files`` in the clone, commit, push; return the sha.

        The clone first catches up with the branch (NetStudio may have pushed to it).
        """
        git("fetch", "--quiet", "origin", cwd=self.clone)
        if git("ls-remote", "--heads", "origin", self.branch, cwd=self.clone).strip():
            git("reset", "--quiet", "--hard", f"origin/{self.branch}", cwd=self.clone)
        for name, data in files.items():
            path = self.clone / name
            if data is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.encode() if isinstance(data, str) else data)
        git("add", "--all", cwd=self.clone)
        git("commit", "--quiet", "--message", message, cwd=self.clone)
        git("push", "--quiet", "origin", f"HEAD:refs/heads/{self.branch}", cwd=self.clone)
        return git("rev-parse", "HEAD", cwd=self.clone).strip()

    def cleanup(self) -> None:
        """Remove the temporary folder."""
        shutil.rmtree(self.root, ignore_errors=True)


class GitTestMixin:
    """A temporary ``GIT_WORKDIR`` and ``file://`` URLs allowed for the test class."""

    @classmethod
    def setUpClass(cls) -> None:
        """Point ``GIT_WORKDIR`` at a temporary folder."""
        cls._workdir = tempfile.mkdtemp(prefix="ns-test-workdir-")
        cls._git_settings = override_settings(GIT_WORKDIR=cls._workdir, GIT_ALLOW_FILE_URLS=True)
        cls._git_settings.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove the temporary folder."""
        super().tearDownClass()
        cls._git_settings.disable()
        shutil.rmtree(cls._workdir, ignore_errors=True)


def make_git_lab(name: str = "evpn-fabric") -> Lab:
    """Create a lab with routers spine1 and spine2, firewall fw1 and app grafana."""
    owner = make_user(f"{name}-owner")
    lab = make_lab(owner, make_host(f"{name}-host"), name=name)
    router = make_template(f"{name} SR Linux")
    firewall = make_template(f"{name} FortiGate", category="firewall")
    for node in ("spine1", "spine2"):
        make_node(lab, router, node)
    make_node(lab, firewall, "fw1")
    make_node(lab, make_app_template(), "grafana")
    return lab


def link(lab: Lab, url: str, **fields) -> GitRemote:
    """Link ``lab`` to ``url`` without authentication (local bare repository)."""
    values = {"branch": "main", "folder": lab.name, "auth": GitRemote.Auth.NONE}
    values.update(fields)
    return GitRemote.objects.create(lab=lab, url=url, **values)
