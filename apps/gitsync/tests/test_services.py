"""Git services against local bare repositories."""

import io
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.core import crypto
from apps.gitsync.models import GitFileState, GitRemote
from apps.gitsync.services import connection, keys, run, status
from apps.gitsync.services.connection import (
    accept_host_key,
    ensure_host_key,
    probe_push,
    test_connection,
)
from apps.gitsync.services.errors import GitBusy, GitError, GitHostKeyChanged
from apps.gitsync.services.fetch import fetch, fetch_if_stale, group_files
from apps.gitsync.services.link import Target, save_link, unlink
from apps.gitsync.services.run import explain, git_env, run_git, scrub
from apps.gitsync.services.urls import check_branch, check_folder, parse_url
from apps.gitsync.services.workdir import has_workdir, locked, workdir
from apps.gitsync.tasks import fetch_git_remote, fetch_git_remotes
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin, git, link, make_git_lab
from apps.labs.models import NodeConfig
from apps.labs.services.configs import add_version

SPINE1 = "hostname spine1\ninterface ethernet-1/1\n"
FW1 = {"fw1/system.conf": b"config system global\n", "fw1/policy.conf": b"policy 1\n"}

ED25519_LINE = (
    "[git.example.com]:223 ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


def make_tar(files: dict[str, bytes]) -> bytes:
    """Return a tar archive of ``files``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path, data in files.items():
            info = tarfile.TarInfo(path.split("/", 1)[1])
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class UrlTests(SimpleTestCase):
    """Accepted URLs, branches and folders."""

    def test_ssh_forms(self) -> None:
        """scp form uses port 22, ssh:// keeps its port."""
        self.assertEqual(parse_url("git@gitlab.example.com:network/labs.git").port, 22)
        parsed = parse_url("ssh://git@git.example.com:223/acme/lab/demo-topo.git")
        self.assertEqual((parsed.kind, parsed.host, parsed.port), ("ssh", "git.example.com", 223))

    def test_https(self) -> None:
        """HTTPS is accepted without user info only."""
        self.assertEqual(parse_url("https://git.example.com/arolo/x.git").kind, "https")
        with self.assertRaises(ValueError):
            parse_url("https://oauth2:secret@git.example.com/arolo/x.git")

    def test_refused(self) -> None:
        """Other schemes, option-like and empty URLs are refused."""
        for url in ("", "-uhelp", "http://h/x.git", "ext::sh -c id", "ftp://h/x", "git@:x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_url(url)

    @override_settings(GIT_ALLOW_FILE_URLS=False)
    def test_file_refused_outside_tests(self) -> None:
        """file:// is refused unless GIT_ALLOW_FILE_URLS."""
        with self.assertRaises(ValueError):
            parse_url("file:///srv/repo.git")

    def test_branch_and_folder(self) -> None:
        """Branch and folder names are checked; slashes are stripped from the folder."""
        self.assertEqual(check_branch("labs/evpn"), "labs/evpn")
        self.assertEqual(check_folder("/labs/evpn-fabric/"), "labs/evpn-fabric")
        self.assertEqual(check_folder(""), "", "empty: the root of the repository")
        self.assertEqual(check_folder(" / "), "")
        for branch in ("-x", "a..b", "a b", "x.lock", "a/"):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                check_branch(branch)
        for folder in ("..", "a/../b", "a b", ".git"):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                check_folder(folder)


class KeyTests(TestCase):
    """SSH key pair of a lab and fingerprints."""

    def test_generate_ssh_key(self) -> None:
        """ed25519, OpenSSH: ssh-keygen reads the private key and finds the public one."""
        lab = make_git_lab()
        remote = link(lab, "git@git.example.com:group/repo.git", auth=GitRemote.Auth.SSH_KEY)
        public = keys.generate_ssh_key(remote)
        remote.refresh_from_db()
        self.assertTrue(public.startswith("ssh-ed25519 "))
        self.assertTrue(public.endswith(" netstudio-evpn-fabric"))
        self.assertEqual(remote.ssh_public_key, public)
        self.assertNotIn("PRIVATE", remote.secret_encrypted)
        private = remote.get_secret()
        self.assertIn("BEGIN OPENSSH PRIVATE KEY", private)
        with git_env(remote) as (env, _secrets):
            key_file = env["GIT_SSH_COMMAND"].split(" -i ")[1].split()[0]
            self.assertEqual(stat.S_IMODE(os.stat(key_file).st_mode), 0o600)
            derived = subprocess.run(
                ["ssh-keygen", "-y", "-f", key_file], capture_output=True, text=True, check=True
            ).stdout.split()[:2]
        self.assertEqual(derived, public.split()[:2])
        self.assertFalse(Path(key_file).exists(), "the key file is removed after the call")

    def test_new_key_replaces(self) -> None:
        """New key: another public key, write access unknown again."""
        lab = make_git_lab()
        remote = link(lab, "git@h.example.com:g/r.git", auth=GitRemote.Auth.SSH_KEY, can_push=True)
        first = keys.generate_ssh_key(remote)
        second = keys.generate_ssh_key(remote)
        remote.refresh_from_db()
        self.assertNotEqual(first, second)
        self.assertIsNone(remote.can_push)

    def test_fingerprint_matches_ssh_keygen(self) -> None:
        """The SHA256 fingerprint is the one ssh-keygen shows."""
        expected = subprocess.run(
            ["ssh-keygen", "-lf", "-"],
            input=ED25519_LINE + "\n",
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()[1]
        self.assertEqual(keys.fingerprint(ED25519_LINE), (expected, "ED25519"))
        rsa = "h ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ"
        both = f"{rsa}\n{ED25519_LINE}"
        self.assertEqual(keys.host_fingerprint(both)[1], "ED25519")


class RunGitTests(GitTestMixin, TestCase):
    """``run_git``: environment, credentials, secrets kept out of output and logs."""

    def setUp(self) -> None:
        """A lab linked with an HTTPS token."""
        self.lab = make_git_lab()
        self.remote = link(
            self.lab,
            "https://git.example.com/g/r.git",
            auth=GitRemote.Auth.HTTPS_TOKEN,
            username="oauth2",
        )
        self.remote.set_secret("glpat-SECRET-token")
        self.remote.save()

    def test_environment(self) -> None:
        """No prompt, no global or system config, no daemon; askpass gives user and token."""
        with (
            mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/tmp/daemon", "GIT_DIR": "/x"}),
            git_env(self.remote) as (env, secrets),
        ):
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertNotIn("SSH_AUTH_SOCK", env)
            self.assertNotIn("GIT_DIR", env)
            self.assertIn("StrictHostKeyChecking=yes", env["GIT_SSH_COMMAND"])
            askpass = env["GIT_ASKPASS"]
            answer = [
                subprocess.run(
                    [askpass, prompt], env=env, capture_output=True, text=True, check=True
                ).stdout.strip()
                for prompt in ("Username for 'https://git.example.com': ", "Password for 'x': ")
            ]
            self.assertEqual(answer, ["oauth2", "glpat-SECRET-token"])
            self.assertIn("glpat-SECRET-token", secrets)
            folder = Path(askpass).parent
        self.assertFalse(folder.exists())

    def test_secrets_scrubbed(self) -> None:
        """Tokens, temporary paths and URL user info never reach output or logs."""
        text = scrub("fatal: https://u:glpat-x@h/r.git /tmp/ns-git-1/k glpat-x", ["glpat-x"])
        self.assertNotIn("glpat-x", text)
        self.assertIn("https://h/r.git", text)
        with self.assertLogs("apps.gitsync.services.run", level="INFO") as logs:
            result = run_git(self.remote, ["--version"])
        self.assertIn("git version", result.stdout)
        self.assertNotIn("glpat-SECRET-token", "\n".join(logs.output))

    def test_repository_settings_that_run_code_are_off(self) -> None:
        """A forged ``.git/config`` cannot start a program (fsmonitor) and links of the
        repository are checked out as plain files, never followed by a later write."""
        values = {
            key: run_git(self.remote, ["config", "--get", key]).stdout.strip()
            for key in ("core.fsmonitor", "core.symlinks", "core.hooksPath")
        }
        self.assertEqual(
            values,
            {"core.fsmonitor": "false", "core.symlinks": "false", "core.hooksPath": "/dev/null"},
        )

    def test_error_explained(self) -> None:
        """A failed command raises ``GitCommandError`` with a message for the user."""
        with self.assertRaises(run.GitCommandError) as caught:
            run_git(self.remote, ["ls-remote", "file:///nonexistent/repo.git"])
        self.assertIn("Repository not found", str(caught.exception))

    def test_403_on_a_read_is_not_a_write_refusal(self) -> None:
        """A 403 means no write access on a push only; on a fetch the token cannot read."""
        stderr = (
            "fatal: unable to access 'https://git.example/r.git/':"
            " The requested URL returned error: 403\n"
        )
        self.assertEqual(run.explain(stderr), run.READ_REFUSED)
        self.assertEqual(run.explain(stderr, writing=True), "No write access to the repository.")
        self.assertEqual(
            run.explain("remote: You are not allowed to push code to this project.", writing=True),
            "No write access to the repository.",
        )
        self.assertIn("Credentials refused", explain("Permission denied (publickey)."))
        self.assertIn("No write access", explain("remote: You are not allowed to upload code."))
        read_only_key = (
            "remote: \nremote: This deploy key does not have write access to this project.\n"
            "remote: \nfatal: Could not read from remote repository.\n\n"
            "Please make sure you have the correct access rights\n"
            "and the repository exists.\n"
        )
        self.assertEqual(explain(read_only_key), "No write access to the repository.")

    def test_error_explained_without_hints(self) -> None:
        """``hint:`` lines are never the reason; a message on several lines reads as one."""
        sparse = (
            "The following paths and/or pathspecs matched paths that exist\n"
            "outside of your sparse-checkout definition, so will not be\n"
            "updated in the index:\n"
            "lab/configs/r1.cfg\n"
            "hint: If you intend to update such entries, try one of the following:\n"
            "hint: * Use the --sparse option.\n"
            'hint: Disable this message with "git config set advice.updateSparsePath false"\n'
        )
        reason = explain(sparse)
        self.assertNotIn("hint", reason)
        self.assertIn("outside of your sparse-checkout definition", reason)
        self.assertTrue(reason.endswith("lab/configs/r1.cfg"))
        self.assertEqual(
            explain("warning: x\nfatal: bad object HEAD\nhint: run git fsck\n"),
            "fatal: bad object HEAD",
        )

    @override_settings(GIT_TIMEOUT=1)
    def test_timeout(self) -> None:
        """A git call that does not end within GIT_TIMEOUT fails with a message."""
        with (
            mock.patch.object(
                run.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)
            ),
            self.assertRaisesMessage(GitError, "did not answer within 1 s"),
        ):
            run_git(self.remote, ["ls-remote", self.remote.url])

    def test_host_key_changed(self) -> None:
        """ssh reporting a changed server key raises ``GitHostKeyChanged``."""
        completed = subprocess.CompletedProcess(
            ["git"], 128, b"", b"@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@"
        )
        with (
            mock.patch.object(run.subprocess, "run", return_value=completed),
            self.assertRaises(GitHostKeyChanged),
        ):
            run_git(self.remote, ["ls-remote", self.remote.url])


class HostKeyTests(GitTestMixin, TestCase):
    """Server key kept at the first SSH connection, a changed key blocks every operation."""

    def setUp(self) -> None:
        """A lab linked over SSH, with a key."""
        self.lab = make_git_lab()
        self.remote = link(
            self.lab, "ssh://git@git.example.com:223/g/r.git", auth=GitRemote.Auth.SSH_KEY
        )
        keys.generate_ssh_key(self.remote)

    def scanned(self, line: str = ED25519_LINE):
        """Patch ssh-keyscan to show ``line``."""
        completed = subprocess.CompletedProcess(["ssh-keyscan"], 0, line + "\n", "")
        return mock.patch.object(connection.subprocess, "run", return_value=completed)

    def test_first_use_keeps_key(self) -> None:
        """ssh-keyscan -p <port> fills host_key with the scanned line as is."""
        with self.scanned() as keyscan:
            ensure_host_key(self.remote)
        command = keyscan.call_args.args[0]
        self.assertEqual(command[-3:], ["-p", "223", "git.example.com"])
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.host_key, ED25519_LINE)
        self.assertIsNotNone(self.remote.host_key_at)
        with git_env(self.remote) as (env, _):
            known = env["GIT_SSH_COMMAND"].split("UserKnownHostsFile=")[1].split()[0]
            self.assertEqual(Path(known).read_text().strip(), ED25519_LINE)

    def test_changed_key_blocks_until_accepted(self) -> None:
        """A changed key is kept pending; every operation is refused until it is accepted."""
        self.remote.host_key = ED25519_LINE
        self.remote.save()
        changed = subprocess.CompletedProcess(
            ["git"], 128, b"", b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"
        )
        new_line = ED25519_LINE.replace("AAAAC3", "AAAAC3").replace("GKJl", "GKJm")
        with (
            mock.patch.object(run.subprocess, "run", return_value=changed),
            mock.patch.object(connection, "scan_host_key", return_value=new_line),
        ):
            result = test_connection(self.remote)
        self.assertFalse(result.ok)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.host_key_pending, new_line)
        self.assertEqual(self.remote.host_key, ED25519_LINE)
        with self.assertRaises(GitHostKeyChanged):
            fetch(self.remote)
        self.assertTrue(accept_host_key(self.remote, None))
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.host_key, self.remote.host_key_pending), (new_line, ""))
        self.assertFalse(accept_host_key(self.remote, None))

    def test_unreadable_new_key_never_accepted_blind(self) -> None:
        """A changed key that could not be read: accept scans again and refuses; the key read
        is pending (the user checks it), the kept key stays until it is accepted."""
        self.remote.host_key = ED25519_LINE
        self.remote.host_key_pending = "unknown"
        self.remote.save()
        with self.scanned(""), self.assertRaisesMessage(GitError, "cannot be read"):
            accept_host_key(self.remote, None)
        self.remote.refresh_from_db()
        self.assertEqual(
            (self.remote.host_key, self.remote.host_key_pending), (ED25519_LINE, "unknown")
        )
        new_line = ED25519_LINE.replace("GKJl", "GKJm")
        with self.scanned(new_line), self.assertRaisesMessage(GitError, "check it"):
            accept_host_key(self.remote, None)
        self.remote.refresh_from_db()
        self.assertEqual(
            (self.remote.host_key, self.remote.host_key_pending), (ED25519_LINE, new_line)
        )
        with self.assertRaises(GitHostKeyChanged):
            ensure_host_key(self.remote)
        self.assertTrue(accept_host_key(self.remote, None))
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.host_key, self.remote.host_key_pending), (new_line, ""))

    def test_unreachable_server(self) -> None:
        """No key shown: the server cannot be reached."""
        with self.scanned(""), self.assertRaisesMessage(GitError, "cannot be reached"):
            ensure_host_key(self.remote)


class ConnectionTests(GitTestMixin, TestCase):
    """``test_connection`` against local bare repositories."""

    def setUp(self) -> None:
        """A lab and an empty bare repository."""
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.lab = make_git_lab()

    def test_empty_repository(self) -> None:
        """Empty repository: reachable, branch missing, write access."""
        remote = link(self.lab, self.repo.url)
        result = test_connection(remote)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(result.branch_found)
        self.assertTrue(result.can_push)
        self.assertIn("not found, the first push creates it", result.message)
        remote.refresh_from_db()
        self.assertTrue(remote.can_push)
        self.assertIsNotNone(remote.last_test_at)
        self.assertEqual(git("branch", "--list", cwd=self.repo.bare), "", "nothing pushed")

    def test_existing_branch(self) -> None:
        """Existing branch: found, write access (the unrelated probe commit is rejected)."""
        head = self.repo.commit({"README.md": "hello\n"})
        remote = link(self.lab, self.repo.url)
        result = test_connection(remote)
        self.assertEqual(result.message, "Connection OK: branch main found, write access")
        self.assertEqual(git("rev-parse", "main", cwd=self.repo.bare).strip(), head)

    def test_read_only(self) -> None:
        """Refused dry-run (403, read-only token or key): can_push = false."""
        remote = link(self.lab, self.repo.url)
        refused = subprocess.CompletedProcess(
            ["git"], 128, "", "remote: You are not allowed to upload code.\nerror: 403"
        )
        real = run.run_git

        def fake(remote, args, **kwargs):
            if args[0] == "push":
                return refused
            return real(remote, args, **kwargs)

        with mock.patch.object(connection, "run_git", side_effect=fake):
            result = test_connection(remote)
        self.assertTrue(result.ok)
        self.assertFalse(result.can_push)
        self.assertIn("read only", result.message)

    def test_missing_repository(self) -> None:
        """No repository at the URL: failed, write access unknown, error kept."""
        remote = link(self.lab, f"file://{self.repo.root}/missing.git", can_push=True)
        result = test_connection(remote)
        self.assertFalse(result.ok)
        remote.refresh_from_db()
        self.assertIsNone(remote.can_push)
        self.assertIn("Repository not found", remote.last_error)

    def test_probe_rejected_line(self) -> None:
        """A porcelain ``!`` line with ``[rejected]`` means the server let NetStudio in."""
        remote = link(self.lab, self.repo.url)
        rejected = subprocess.CompletedProcess(
            ["git"], 1, "To x\n!\tHEAD:refs/heads/main\t[rejected] (fetch first)\nDone\n", ""
        )
        real = run.run_git
        with mock.patch.object(
            connection,
            "run_git",
            side_effect=lambda r, a, **k: rejected if a[0] == "push" else real(r, a, **k),
        ):
            self.assertTrue(probe_push(remote))


class FetchTests(GitTestMixin, TestCase):
    """``fetch``: working copy, heads, counts, file states, node statuses."""

    def setUp(self) -> None:
        """A lab with routers, a bare repository with the folders of two labs."""
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.lab = make_git_lab()
        self.nodes = {node.name: node for node in self.lab.nodes.all()}
        self.first = self.repo.commit(
            {
                "README.md": "root file\n",
                "evpn-fabric/configs/spine1.cfg": SPINE1,
                "evpn-fabric/configs/spine2.cfg": "hostname spine2\n",
                **{f"evpn-fabric/configs/{name}": data for name, data in FW1.items()},
                "evpn-fabric/configs/old-node.cfg": "gone\n",
                "evpn-fabric/configs/grafana.cfg": "app\n",
                "evpn-fabric/evpn-fabric.clab.yml": "name: evpn-fabric\n",
                "other-lab/configs/r1.cfg": "other\n",
            },
            "evpn-fabric: first",
        )
        self.remote = link(self.lab, self.repo.url)

    def statuses(self) -> dict[str, str]:
        """Return the Git status of each router and firewall, by name."""
        nodes = list(self.lab.nodes.with_configs())
        result = status.node_statuses(self.remote, nodes)
        return {node.name: result[node.pk] for node in nodes}

    def test_first_fetch(self) -> None:
        """Partial sparse clone, heads, counts and one state per file or node folder."""
        fetch(self.remote)
        self.remote.refresh_from_db()
        path = workdir(self.remote)
        self.assertTrue(has_workdir(self.remote))
        self.assertEqual(git("config", "remote.origin.promisor", cwd=path).strip(), "true")
        self.assertTrue((path / "evpn-fabric/configs/spine1.cfg").exists())
        self.assertFalse((path / "other-lab").exists(), "sparse checkout of the lab folder")
        self.assertEqual(self.remote.remote_head, self.first)
        self.assertEqual((self.remote.ahead, self.remote.behind), (0, 1))
        self.assertIsNotNone(self.remote.last_fetch_at)
        states = {state.path: state for state in GitFileState.objects.filter(remote=self.remote)}
        self.assertEqual(
            sorted(states),
            [
                "configs/fw1/",
                "configs/grafana.cfg",
                "configs/old-node.cfg",
                "configs/spine1.cfg",
                "configs/spine2.cfg",
            ],
        )
        self.assertEqual(states["configs/spine1.cfg"].node, self.nodes["spine1"])
        self.assertEqual(states["configs/fw1/"].node, self.nodes["fw1"])
        self.assertIsNone(states["configs/old-node.cfg"].node)
        self.assertIsNone(states["configs/grafana.cfg"].node, "apps have no configuration")
        spine1 = states["configs/spine1.cfg"]
        self.assertEqual(spine1.base_sha256, "")
        self.assertEqual(spine1.local_sha256, status.sha256(SPINE1.encode()))
        self.assertEqual(spine1.remote_sha256, spine1.local_sha256)

    def test_node_statuses(self) -> None:
        """Same content: in sync; other content: both sides; no version: repository."""
        add_version(self.nodes["spine1"], SPINE1.encode(), NodeConfig.Origin.UPLOAD)
        add_version(self.nodes["spine2"], b"hostname spine2-new\n", NodeConfig.Origin.UPLOAD)
        add_version(self.nodes["fw1"], make_tar(FW1), NodeConfig.Origin.UPLOAD)
        fetch(self.remote)
        self.assertEqual(self.statuses(), {"spine1": "sync", "spine2": "both", "fw1": "sync"})

    def test_statuses_against_base(self) -> None:
        """With a base: NetStudio change, repository change, unchanged."""
        add_version(self.nodes["spine1"], b"hostname spine1-v2\n", NodeConfig.Origin.UPLOAD)
        add_version(self.nodes["spine2"], b"hostname spine2\n", NodeConfig.Origin.UPLOAD)
        self.remote.base_head = self.first
        self.remote.save()
        self.repo.commit({"evpn-fabric/configs/fw1/policy.conf": b"policy 2\n"}, "fw1")
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.behind, 1, "commits since the base touching the folder")
        self.assertEqual(self.statuses(), {"spine1": "local", "spine2": "sync", "fw1": "remote"})

    def test_new_commits_counted_for_the_folder_only(self) -> None:
        """Commits of another folder are not counted; the remote state follows the repository."""
        fetch(self.remote)
        self.repo.commit({"other-lab/configs/r1.cfg": "other 2\n"}, "other lab")
        self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1\n!\n"}, "spine1")
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.ahead, self.remote.behind), (0, 2))
        spine1 = GitFileState.objects.get(remote=self.remote, path="configs/spine1.cfg")
        self.assertNotEqual(spine1.local_sha256, spine1.remote_sha256)

    def test_unpushed_commit_is_ahead(self) -> None:
        """A commit in the working copy, not pushed: ahead 1, local state follows it."""
        self.remote.base_head = self.first
        self.remote.save()
        fetch(self.remote)
        path = workdir(self.remote)
        (path / "evpn-fabric/configs/spine1.cfg").write_text("hostname spine1 local\n")
        git("commit", "--quiet", "--all", "--message", "local", cwd=path)
        add_version(self.nodes["spine1"], b"hostname spine1 local\n", NodeConfig.Origin.UPLOAD)
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.ahead, 1)
        local = GitFileState.objects.get(remote=self.remote, path="configs/spine1.cfg")
        self.assertEqual(local.local_sha256, status.sha256(b"hostname spine1 local\n"))
        self.assertEqual(self.statuses()["spine1"], "local")

    def test_missing_working_copy_cloned_again(self) -> None:
        """A missing working copy is cloned again at the next fetch."""
        fetch(self.remote)
        shutil.rmtree(workdir(self.remote))
        fetch(self.remote)
        self.assertTrue(has_workdir(self.remote))

    def test_missing_branch(self) -> None:
        """Branch not created yet: empty remote, nothing to pull, no error."""
        self.remote.branch = "labs/evpn"
        self.remote.save()
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.remote_head, self.remote.behind), ("", 0))
        self.assertEqual(self.remote.last_error, "")
        self.assertFalse(GitFileState.objects.filter(remote=self.remote).exists())
        self.repo.branch = "labs/evpn"
        head = self.repo.commit({"evpn-fabric/configs/spine1.cfg": "v2\n"}, "branch created")
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.remote_head, self.remote.behind), (head, 2))

    def test_failure_kept(self) -> None:
        """A failed fetch keeps the reason and changes nothing else."""
        fetch(self.remote)
        self.remote.refresh_from_db()
        head = self.remote.remote_head
        self.remote.url = f"file://{self.repo.root}/missing.git"
        self.remote.save()
        git("remote", "set-url", "origin", self.remote.url, cwd=workdir(self.remote))
        with self.assertRaises(GitError):
            fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.remote_head, head)
        self.assertIn("Repository not found", self.remote.last_error)

    def test_fetch_if_stale(self) -> None:
        """At most one fetch a minute from the tab."""
        self.assertTrue(fetch_if_stale(self.remote))
        self.remote.refresh_from_db()
        self.assertFalse(fetch_if_stale(self.remote))

    def test_busy(self) -> None:
        """One git command at a time on a working copy."""
        with locked(self.remote), self.assertRaises(GitBusy), locked(self.remote, wait=0.3):
            pass

    def test_tasks(self) -> None:
        """Beat queues one fetch per linked lab; a failure is logged, not raised."""
        with mock.patch.object(fetch_git_remote, "delay") as delay:
            self.assertEqual(fetch_git_remotes(), 1)
        delay.assert_called_once_with(self.remote.pk)
        self.assertTrue(fetch_git_remote(self.remote.pk))
        GitRemote.objects.filter(pk=self.remote.pk).update(url="file:///nonexistent.git")
        shutil.rmtree(workdir(self.remote))
        with self.assertLogs("apps.gitsync.tasks.fetch", level="WARNING"):
            self.assertFalse(fetch_git_remote(self.remote.pk))
        self.assertFalse(fetch_git_remote(0))


class GroupTests(SimpleTestCase):
    """Files of ``configs/`` grouped by node, digests and the status table."""

    def test_group_files(self) -> None:
        """A .cfg file per node, a folder per multi-file node, other files on their own."""
        groups = group_files(
            {
                "configs/spine1.cfg": b"a",
                "configs/fw1/a.conf": b"x",
                "configs/fw1/sub/b.conf": b"y",
                "configs/notes.txt": b"n",
            }
        )
        self.assertEqual(groups["configs/spine1.cfg"], ("spine1", status.sha256(b"a")))
        self.assertEqual(
            groups["configs/fw1/"],
            ("fw1", status.tree_digest([("a.conf", b"x"), ("sub/b.conf", b"y")])),
        )
        self.assertEqual(groups["configs/notes.txt"][0], "")

    def test_derive(self) -> None:
        """Status from the latest version and the base, local and remote digests."""
        state = GitFileState(base_sha256="B", local_sha256="B", remote_sha256="B")
        cases = [
            ("B", state, "sync"),
            ("N", state, "local"),
            ("", GitFileState(base_sha256="B", local_sha256="B", remote_sha256="R"), "remote"),
            ("B", GitFileState(base_sha256="B", local_sha256="B", remote_sha256="R"), "remote"),
            ("N", GitFileState(base_sha256="B", local_sha256="B", remote_sha256="R"), "both"),
            ("R", GitFileState(base_sha256="B", local_sha256="B", remote_sha256="R"), "sync"),
            ("N", None, "local"),
            ("", None, ""),
            # No version (never saved, or every version deleted): the file is in the repository.
            ("", GitFileState(base_sha256="B", local_sha256="L", remote_sha256="B"), "remote"),
            ("", GitFileState(base_sha256="B", local_sha256="B", remote_sha256="B"), "remote"),
            ("", GitFileState(base_sha256="B", local_sha256="B", remote_sha256=""), ""),
        ]
        for latest, file_state, expected in cases:
            with self.subTest(latest=latest, expected=expected):
                self.assertEqual(status.derive(latest, file_state), expected)


class LinkTests(GitTestMixin, TestCase):
    """Link, change and unlink."""

    def setUp(self) -> None:
        """A lab."""
        self.lab = make_git_lab()

    def test_new_ssh_link_generates_key(self) -> None:
        """Linking with SSH generates the key pair."""
        remote = GitRemote(
            lab=self.lab, url="git@h.example.com:g/r.git", branch="main", folder="evpn-fabric"
        )
        save_link(remote, None)
        remote.refresh_from_db()
        self.assertTrue(remote.ssh_public_key.startswith("ssh-ed25519 "))
        self.assertTrue(remote.has_secret)

    def test_change_resets_state(self) -> None:
        """A new branch drops the working copy and the Git state; the server key stays."""
        repo = BareRepo()
        self.addCleanup(repo.cleanup)
        repo.commit({"evpn-fabric/configs/spine1.cfg": SPINE1})
        remote = link(self.lab, repo.url, host_key="kept")
        fetch(remote)
        remote.refresh_from_db()
        remote.last_pull_at = remote.last_push_at = timezone.now()
        remote.last_pull_by = remote.last_push_by = self.lab.owner
        remote.save()
        previous = Target.of(remote)
        remote.branch = "other"
        save_link(remote, previous)
        remote.refresh_from_db()
        self.assertFalse(has_workdir(remote))
        self.assertEqual((remote.remote_head, remote.behind), ("", 0))
        self.assertIsNone(remote.last_fetch_at)
        last = (remote.last_pull_at, remote.last_pull_by, remote.last_push_at, remote.last_push_by)
        self.assertEqual(last, (None, None, None, None), "the dates were of the old place")
        self.assertFalse(GitFileState.objects.filter(remote=remote).exists())
        self.assertEqual(remote.host_key, "kept")

    def test_auth_switch(self) -> None:
        """SSH to HTTPS: the key goes, the token is stored; HTTPS to none: no secret."""
        remote = GitRemote(
            lab=self.lab, url="git@h.example.com:g/r.git", branch="main", folder="evpn-fabric"
        )
        save_link(remote, None)
        previous = Target.of(remote)
        remote.url = "https://h.example.com/g/r.git"
        remote.auth = GitRemote.Auth.HTTPS_TOKEN
        remote.username = "oauth2"
        save_link(remote, previous, "glpat-1")
        remote.refresh_from_db()
        self.assertEqual((remote.ssh_public_key, remote.get_secret()), ("", "glpat-1"))
        self.assertEqual(remote.host_key, "")
        previous = Target.of(remote)
        remote.auth = GitRemote.Auth.NONE
        save_link(remote, previous)
        remote.refresh_from_db()
        self.assertEqual((remote.secret_encrypted, remote.username), ("", ""))

    def test_unlink(self) -> None:
        """Unlink removes the link and the working copy, never the saved configurations."""
        repo = BareRepo()
        self.addCleanup(repo.cleanup)
        repo.commit({"evpn-fabric/configs/spine1.cfg": SPINE1})
        node = self.lab.nodes.get(name="spine1")
        add_version(node, SPINE1.encode(), NodeConfig.Origin.UPLOAD)
        remote = link(self.lab, repo.url)
        fetch(remote)
        path = workdir(remote)
        unlink(remote)
        self.assertFalse(path.exists())
        self.assertFalse(GitRemote.objects.filter(lab=self.lab).exists())
        self.assertEqual(NodeConfig.objects.filter(node=node).count(), 1)
        self.assertTrue(git("rev-parse", "main", cwd=repo.bare).strip())

    def test_secret_encrypted(self) -> None:
        """The token is stored with FIELD_ENCRYPTION_KEY."""
        remote = link(self.lab, "https://h.example.com/g/r.git", auth="https_token")
        remote.set_secret("glpat-2")
        self.assertEqual(crypto.decrypt(remote.secret_encrypted), "glpat-2")
