"""Git commit, push and pull against local bare repositories.

Every case: commit, push, rejected push, pull fast-forward, pull with rebase,
conflict with each resolution, ignored files, missing working copy. Then the operations
(Activity rows) that run them.
"""

import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.files.base import ContentFile
from django.test import TestCase
from django.utils import timezone

from apps.catalog.models import Template
from apps.catalog.tests.helpers import make_template
from apps.gitsync.models import GitRemote
from apps.gitsync.services import run, status
from apps.gitsync.services.commit import commit, commit_rows, default_message
from apps.gitsync.services.errors import GitBusy, GitError, GitPushRejected
from apps.gitsync.services.fetch import fetch
from apps.gitsync.services.history import make_tar, node_files
from apps.gitsync.services.operations import (
    active_git_operation,
    failed_git_operation,
    lost_after,
    run_operation,
    start_git_operation,
    sweep_lost_git_operations,
)
from apps.gitsync.services.pull import NETSTUDIO, REPOSITORY, pull, pull_preview
from apps.gitsync.services.push import push, push_preview, unpushed_shas
from apps.gitsync.services.run import GitCommandError, explain
from apps.gitsync.services.workdir import ensure_workdir, locked, workdir
from apps.gitsync.tasks import run_git_operation
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin, git, link, make_git_lab
from apps.labs.models import NodeConfig, NodeFile
from apps.labs.services.configs import add_version, config_bytes, delete_version
from apps.labs.tests.helpers import make_node
from apps.labs.tests.test_configs import make_bomb
from apps.operations.models import Operation
from apps.operations.services.activity import operation_title

FW1_FILES = [("policy.conf", b"policy 1\n"), ("system.conf", b"config system global\n")]


class GitOperationCase(GitTestMixin, TestCase):
    """A lab linked to an empty bare repository, with a user who has an SSO name and email."""

    def setUp(self) -> None:
        """Bare repository, lab, remote, nodes by name."""
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.lab = make_git_lab()
        self.user = self.lab.owner
        self.user.first_name, self.user.last_name = "Alice", "A."
        self.user.email = "alice@example.com"
        self.user.save()
        self.remote = link(self.lab, self.repo.url)
        self.nodes = {node.name: node for node in self.lab.nodes.all()}

    def version(self, node: str, text: str | bytes, comment: str = "") -> NodeConfig:
        """Save ``text`` as the next version of ``node``."""
        data = text.encode() if isinstance(text, str) else text
        node_obj = self.nodes[node]
        return add_version(node_obj, data, NodeConfig.Origin.UPLOAD, self.user, comment).config

    def remote_file(self, name: str, ref: str = "main") -> str:
        """Return a file of the bare repository at ``ref``."""
        return git("show", f"{ref}:evpn-fabric/{name}", cwd=self.repo.bare)

    def commit_all(self, push_after: bool = True, message: str = "evpn-fabric: configs"):
        """Commit the latest version of every node that has one."""
        items = [
            (node, node.configs.order_by("-version").first())
            for node in sorted(self.nodes.values(), key=lambda item: item.name)
            if node.template.keeps_configs and node.configs.exists()
        ]
        return commit(self.remote, self.user, items, message, push_after)

    def statuses(self) -> dict[str, str]:
        """Return the Git status of each router and firewall, by name."""
        nodes = list(self.lab.nodes.with_configs())
        found = status.node_statuses(self.remote, nodes)
        return {node.name: found[node.pk] for node in nodes}


class CommitTests(GitOperationCase):
    """Commit: files, author, committer, git_commit, no change, push after."""

    def test_commit_and_push_to_an_empty_repository(self) -> None:
        """The first push creates the branch; files, clab file, author and committer."""
        spine1 = self.version("spine1", "hostname spine1\n", "BGP OK")
        fw1 = self.version("fw1", make_tar(FW1_FILES))
        lines: list[str] = []
        items = [(self.nodes["fw1"], fw1), (self.nodes["spine1"], spine1)]
        result = commit(self.remote, self.user, items, "evpn-fabric: BGP OK", True, lines.append)
        self.assertEqual(result.committed, ["fw1 v1", "spine1 v1"])
        self.assertTrue(result.push.pushed)
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1\n")
        self.assertEqual(self.remote_file("configs/fw1/policy.conf"), "policy 1\n")
        self.assertIn("name: evpn-fabric", self.remote_file("evpn-fabric.clab.yml"))
        self.assertIn("configs/spine1.cfg", self.remote_file("evpn-fabric.clab.yml"))
        author = git("log", "-1", "--format=%an <%ae>|%cn <%ce>|%s", cwd=self.repo.bare).strip()
        self.assertEqual(
            author, "Alice A. <alice@example.com>|NetStudio <alice@example.com>|evpn-fabric: BGP OK"
        )
        spine1.refresh_from_db()
        self.assertEqual(spine1.git_commit, result.sha)
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.base_head, self.remote.ahead), (result.sha, 0))
        self.assertEqual(self.remote.last_push_by, self.user)
        self.assertEqual(self.statuses(), {"spine1": "sync", "spine2": "", "fw1": "sync"})
        self.assertTrue(any(line.startswith("commit ") for line in lines))
        self.assertTrue(any(line.startswith("push main") for line in lines))

    def test_unchanged_nodes_not_committed(self) -> None:
        """A node whose file would not change is left out; nothing changed: no commit."""
        self.version("spine1", "hostname spine1\n")
        first = self.commit_all()
        self.version("spine2", "hostname spine2\n")
        second = self.commit_all()
        self.assertEqual((second.committed, second.unchanged), (["spine2 v1"], ["spine1 v1"]))
        third = self.commit_all()
        self.assertEqual(third.sha, "")
        self.assertEqual(third.committed, [])
        self.assertNotEqual(first.sha, second.sha)
        self.assertEqual(git("rev-list", "--count", "main", cwd=self.repo.bare).strip(), "2")

    def test_topology_alone_is_committed(self) -> None:
        """No node chosen: a change of the topology alone makes a commit of the YAML only."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        self.lab.mgmt_subnet = "172.31.9.0/24"
        self.lab.save(update_fields=["mgmt_subnet"])
        lines: list[str] = []
        result = commit(self.remote, self.user, [], "evpn-fabric: subnet", True, lines.append)
        self.assertTrue(result.sha)
        self.assertEqual((result.committed, result.topology, result.files), ([], True, []))
        self.assertIn("172.31.9.0/24", self.remote_file("evpn-fabric.clab.yml"))
        changed = git("show", "--name-only", "--format=", "main", cwd=self.repo.bare).split()
        self.assertEqual(changed, ["evpn-fabric/evpn-fabric.clab.yml"])
        self.assertIn("write evpn-fabric/evpn-fabric.clab.yml", lines)
        again = commit(self.remote, self.user, [], "nothing", True)
        self.assertEqual(again.sha, "")

    def test_node_files_follow_the_lab(self) -> None:
        """The node files are written under ``files/``; a removed file leaves the repository."""
        node = self.nodes["spine1"]
        kept = NodeFile.objects.create(node=node, name="motd", path="/etc/motd", content=b"hello\n")
        gone = NodeFile.objects.create(
            node=node, name="banner", path="/etc/banner", content=b"bye\n"
        )
        first = commit(self.remote, self.user, [], "files", True)
        self.assertEqual(first.files, ["files/spine1/banner", "files/spine1/motd"])
        self.assertEqual(self.remote_file("files/spine1/motd"), "hello\n")
        self.assertIn("files/spine1/motd", self.remote_file("evpn-fabric.clab.yml"))
        gone.delete()
        kept.content = b"hello again\n"
        kept.save()
        second = commit(self.remote, self.user, [], "files", True)
        self.assertEqual(second.files, ["files/spine1/banner", "files/spine1/motd"])
        names = git("ls-tree", "-r", "--name-only", "main", cwd=self.repo.bare).split()
        self.assertNotIn("evpn-fabric/files/spine1/banner", names)
        self.assertEqual(self.remote_file("files/spine1/motd"), "hello again\n")
        kept.delete()
        third = commit(self.remote, self.user, [], "files", True)
        self.assertEqual(third.files, ["files/spine1/motd"])
        names = git("ls-tree", "-r", "--name-only", "main", cwd=self.repo.bare).split()
        self.assertFalse([name for name in names if "/files/" in name])

    def test_commit_without_push_waits(self) -> None:
        """Unchecked "Push after commit": the commit waits, the lab shows it is ahead."""
        self.version("spine1", "hostname spine1\n")
        result = self.commit_all(push_after=False)
        self.assertIsNone(result.push)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.ahead, 1)
        self.assertEqual(self.statuses()["spine1"], "local")
        self.assertEqual(unpushed_shas(self.remote), {result.sha})
        rows = {row.node.name: row for row in commit_rows(self.remote)}
        self.assertEqual(rows["spine1"].note, "Already committed, not pushed")
        self.assertFalse(rows["spine1"].checked)
        pushed = push(self.remote, self.user)
        self.assertTrue(pushed.pushed)
        self.assertEqual(unpushed_shas(self.remote), set())
        self.assertEqual(push(self.remote, self.user).pushed, False, "nothing left to push")

    def test_text_replaces_folder(self) -> None:
        """A node whose configuration changes from several files to one text file."""
        self.version("fw1", make_tar(FW1_FILES))
        self.commit_all()
        self.version("fw1", "config all\n")
        self.commit_all()
        files = git("ls-tree", "-r", "--name-only", "main", cwd=self.repo.bare).split()
        self.assertIn("evpn-fabric/configs/fw1.cfg", files)
        self.assertNotIn("evpn-fabric/configs/fw1/policy.conf", files)

    def test_stored_bomb_refuses_the_commit(self) -> None:
        """An archive past the extraction limits (stored before the upload check, B2-5) is not
        expanded: the commit is refused with the reason, the status still reads."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        config = NodeConfig(
            node=self.nodes["fw1"], version=1, sha256="b" * 64, origin=NodeConfig.Origin.UPLOAD
        )
        config.file.save("bomb.tar", ContentFile(make_bomb()), save=False)
        config.save()
        self.assertEqual(self.statuses()["fw1"], "local")
        before = git("rev-parse", "main", cwd=self.repo.bare)
        with self.assertRaisesMessage(
            GitError, "fw1 v1 cannot be committed: The archive holds more than 10 MB"
        ):
            self.commit_all()
        self.assertEqual(git("rev-parse", "main", cwd=self.repo.bare), before)

    def outside(self) -> Path:
        """Return an empty folder outside the working copy, removed after the test."""
        folder = Path(tempfile.mkdtemp(prefix="ns-test-outside-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        return folder

    def commit_link(self, name: str, target: Path) -> None:
        """Commit a symbolic link ``<folder>/<name>`` to ``target`` in the repository."""
        self.repo.commit({"evpn-fabric/keep": "x\n"}, "folder")
        link_path = self.repo.clone / "evpn-fabric" / name
        link_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link_path)
        git("add", "--all", cwd=self.repo.clone)
        git("commit", "--quiet", "--message", "link", cwd=self.repo.clone)
        git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=self.repo.clone)

    def test_linked_configs_folder_of_the_repository_refused(self) -> None:
        """A ``configs`` link in the repository is never written through: refused, clear."""
        outside = self.outside()
        self.commit_link("configs", outside)
        self.version("fw1", make_tar(FW1_FILES))
        self.version("spine1", "hostname spine1\n")
        with self.assertRaisesMessage(GitError, "evpn-fabric/configs"):
            self.commit_all()
        self.assertEqual(list(outside.iterdir()), [])

    def test_linked_folder_in_the_working_copy_refused(self) -> None:
        """A link left in a working copy made before links were checked out as files: no
        write, no removal through it (folder of the lab, configs)."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        path = workdir(self.remote)
        for name in ("evpn-fabric/configs", "evpn-fabric"):
            with self.subTest(name=name):
                outside = self.outside()
                (outside / "fw1").mkdir()
                (outside / "fw1" / "keep.conf").write_text("keep\n")
                (outside / "spine1.cfg").write_text("keep\n")
                moved = path / f"{name}.real"
                (path / name).rename(moved)
                os.symlink(outside, path / name)
                self.version("fw1", make_tar(FW1_FILES))
                self.version("spine1", f"hostname spine1 {name}\n")
                with self.assertRaisesMessage(GitError, "symbolic link"):
                    self.commit_all()
                self.assertEqual((outside / "fw1" / "keep.conf").read_text(), "keep\n")
                self.assertEqual((outside / "spine1.cfg").read_text(), "keep\n")
                # The failed commit put the working copy back: a folder again, nothing left.
                self.assertFalse((path / name).is_symlink())
                self.assertFalse(moved.exists())
                self.assertEqual(git("status", "--porcelain", cwd=path), "")

    def test_failed_commit_leaves_a_clean_working_copy(self) -> None:
        """A commit that fails half-way leaves nothing behind for the next commit."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        spine1 = self.version("spine1", "hostname spine1 half-way\n")
        bomb = NodeConfig(
            node=self.nodes["fw1"], version=1, sha256="b" * 64, origin=NodeConfig.Origin.UPLOAD
        )
        bomb.file.save("bomb.tar", ContentFile(make_bomb()), save=False)
        bomb.save()
        items = [(self.nodes["spine1"], spine1), (self.nodes["fw1"], bomb)]
        with self.assertRaises(GitError):
            commit(self.remote, self.user, items, "half-way", False)
        path = workdir(self.remote)
        self.assertEqual(git("status", "--porcelain", "--untracked-files=all", cwd=path), "")
        self.assertEqual((path / "evpn-fabric/configs/spine1.cfg").read_text(), "hostname spine1\n")

    def test_kept_working_copy_of_another_folder(self) -> None:
        """A copy kept from a link to another folder of the repository: its sparse checkout
        follows the folder, the commit works."""
        self.repo.commit({"other-lab/configs/r1.cfg": "hostname r1\n"}, "other lab")
        self.remote.folder = "other-lab"
        with locked(self.remote):
            ensure_workdir(self.remote)
        self.remote.folder = "evpn-fabric"
        self.remote.save()
        spine1 = self.version("spine1", "hostname spine1 kept copy\n")
        result = self.commit_all()
        self.assertIn(f"spine1 v{spine1.version}", result.committed)
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1 kept copy\n")
        listed = git("sparse-checkout", "list", cwd=workdir(self.remote))
        self.assertEqual(listed.split(), ["evpn-fabric"])

    def test_kept_working_copy_of_an_ssh_url_with_a_user(self) -> None:
        """An SSH URL with a user part (``git@``) matches the ``origin`` of the kept copy:
        the copy is reused, not cloned again (the scrubbed stdout of ``run_git`` drops the
        user). Another URL still starts again."""
        with locked(self.remote):
            path = ensure_workdir(self.remote)
        marker = path / ".git" / "kept"
        for url in (
            "git@git.example.com:group/repo.git",
            "ssh://git@git.example.com:223/group/repo.git",
        ):
            with self.subTest(url=url):
                git("remote", "set-url", "origin", url, cwd=path)
                marker.write_text("kept\n")
                self.remote.url = url
                with locked(self.remote):
                    self.assertEqual(ensure_workdir(self.remote), path)
                self.assertTrue(marker.exists(), "the working copy was cloned again")
        self.remote.url = "ssh://other@git.example.com:223/group/repo.git"
        with (
            mock.patch(
                "apps.gitsync.services.workdir.branch_exists", side_effect=GitError("clone")
            ),
            locked(self.remote),
            self.assertRaisesMessage(GitError, "clone"),
        ):
            ensure_workdir(self.remote)
        self.assertFalse(marker.exists())

    def test_deleted_lab_leaves_no_working_copy(self) -> None:
        """Deleting the lab (or the link) removes its working copy; the repository stays."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        path = workdir(self.remote)
        self.assertTrue(path.is_dir())
        with self.captureOnCommitCallbacks(execute=True):
            self.lab.delete()
        self.assertFalse(path.exists())
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1\n")

    def test_rows_and_message(self) -> None:
        """Dialog rows: latest version checked, nodes without versions not; message prefill."""
        self.version("spine1", "hostname spine1\n", "BGP OK")
        rows = {row.node.name: row for row in commit_rows(self.remote)}
        self.assertEqual(list(rows), ["fw1", "spine1", "spine2"], "routers and firewalls only")
        self.assertTrue(rows["spine1"].checked)
        self.assertFalse(rows["spine2"].checked)
        self.assertIn("No saved configuration", rows["spine2"].note)
        items = [(rows["spine1"].node, rows["spine1"].latest)]
        self.assertEqual(default_message(self.lab, items), "evpn-fabric: spine1 v1 (BGP OK)")


class PushTests(GitOperationCase):
    """Push refused when the branch moved; never forced."""

    def test_rejected_push(self) -> None:
        """Another clone pushed: push refused, commit kept, bar counts updated."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "spine2 by Jane")
        self.version("spine1", "hostname spine1 v2\n")
        result = self.commit_all()
        self.assertTrue(result.sha)
        self.assertIn("Push refused", result.push_error)
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.ahead, self.remote.behind), (1, 1))
        with self.assertRaises(GitPushRejected):
            push(self.remote, self.user)
        preview = push_preview(self.remote)
        self.assertTrue(preview.moved)
        self.assertEqual([item.sha for item in preview.commits], [result.sha])
        remote_spine1 = self.remote_file("configs/spine1.cfg")
        self.assertEqual(remote_spine1, "hostname spine1\n", "nothing forced")

    def test_server_rejection_detected(self) -> None:
        """A porcelain ``[rejected]`` line from the server raises ``GitPushRejected``."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all(push_after=False)
        rejected = mock.Mock(
            returncode=1, stdout="To x\n!\tHEAD:refs/heads/main\t[rejected] (fetch first)\n"
        )
        rejected.stderr = ""
        from apps.gitsync.services import push as push_module

        real = push_module.run_git

        def fake(remote, args, **kwargs):
            if args[0] == "push":
                return rejected
            return real(remote, args, **kwargs)

        with (
            mock.patch.object(push_module, "run_git", side_effect=fake),
            self.assertRaises(GitPushRejected),
        ):
            push(self.remote, self.user)


class PullTests(GitOperationCase):
    """Pull: preview, fast-forward, rebase, conflicts with each resolution, ignored files."""

    def setUp(self) -> None:
        """NetStudio committed and pushed spine1 and fw1."""
        super().setUp()
        self.version("spine1", "hostname spine1\nbgp 1\n")
        self.version("fw1", make_tar(FW1_FILES))
        self.commit_all()

    def test_fast_forward(self) -> None:
        """No local commit: preview, then each changed file becomes a version, origin Git."""
        sha = self.repo.commit(
            {
                "evpn-fabric/configs/spine2.cfg": "hostname spine2\n",
                "evpn-fabric/configs/fw1/policy.conf": "policy 2\n",
                "evpn-fabric/configs/leaf3.cfg": "hostname leaf3\n",
                "evpn-fabric/configs/grafana.cfg": "app\n",
                "other-lab/configs/r1.cfg": "other\n",
            },
            "Jane: spine2 and fw1",
        )
        preview = pull_preview(self.remote)
        self.assertEqual(preview.remote_head, sha)
        self.assertEqual([item.short for item in preview.commits], [sha[:7]])
        self.assertEqual(
            [(item.node.name, item.next_version, item.conflict) for item in preview.nodes],
            [("fw1", 2, False), ("spine2", 1, False)],
        )
        self.assertEqual(preview.ignored, ["configs/grafana.cfg", "configs/leaf3.cfg"])
        self.assertIn("+policy 2", "\n".join(preview.nodes[0].diff))
        self.assertEqual(NodeConfig.objects.filter(origin="git").count(), 0, "preview is read-only")
        result = pull(self.remote, self.user, {}, sha)
        self.assertEqual(result.versions, ["fw1 v2", "spine2 v1"])
        spine2 = NodeConfig.objects.get(node=self.nodes["spine2"])
        self.assertEqual(
            (spine2.origin, spine2.git_commit, spine2.comment, spine2.created_by),
            ("git", sha, f"{sha[:7]} Jane: spine2 and fw1", self.user),
        )
        fw1 = NodeConfig.objects.get(node=self.nodes["fw1"], version=2)
        self.assertEqual(
            status.config_digest(fw1),
            node_files(
                {
                    "configs/fw1/policy.conf": b"policy 2\n",
                    "configs/fw1/system.conf": FW1_FILES[1][1],
                }
            )["configs/fw1/"][2],
        )
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.base_head, self.remote.behind), (sha, 0))
        self.assertEqual(self.remote.last_pull_by, self.user)
        self.assertEqual(self.statuses(), {"spine1": "sync", "spine2": "sync", "fw1": "sync"})
        again = pull(self.remote, self.user, {}, sha)
        self.assertEqual(again.versions, [], "nothing more to pull")

    def test_router_without_extraction(self) -> None:
        """An XRd router (no extraction) gets its pulled file as a version, then commits it."""
        xrd = make_template(
            "Cisco XRd git",
            kind=Template.Kind.CISCO_XRD,
            default_image="xrd:24.4.1",
            config_extraction=False,
        )
        self.assertFalse(xrd.config_extraction)
        self.nodes["pe1"] = make_node(self.lab, xrd, "pe1")
        sha = self.repo.commit({"evpn-fabric/configs/pe1.cfg": "hostname pe1\n"}, "Jane: pe1")
        preview = pull_preview(self.remote)
        self.assertEqual([item.node.name for item in preview.nodes], ["pe1"])
        self.assertEqual(preview.ignored, [])
        result = pull(self.remote, self.user, {}, sha)
        self.assertEqual(result.versions, ["pe1 v1"])
        config = NodeConfig.objects.get(node=self.nodes["pe1"])
        self.assertEqual((config.origin, config.content), ("git", "hostname pe1\n"))
        self.assertEqual(self.statuses()["pe1"], "sync")
        self.version("pe1", "hostname pe1\nbgp\n")
        rows = {row.node.name: row for row in commit_rows(self.remote)}
        self.assertIn("pe1", rows)

    def test_folder_past_the_limits_ignored(self) -> None:
        """A repository folder that expands past 10 MB (B2-5): the preview does not show it and
        says the pull ignores it and why, not "Becomes v2" (O10); the pull ignores it, like any
        refused file."""
        sha = self.repo.commit(
            {
                "evpn-fabric/configs/fw1/big.conf": bytes(11 * 1024 * 1024),
                "evpn-fabric/configs/spine1.cfg": "hostname spine1\nbgp 2\n",
            }
        )
        preview = pull_preview(self.remote)
        fw1 = next(item for item in preview.nodes if item.node.name == "fw1")
        # One wording for one limit: the diff line gives the reason of the card (O10 note).
        self.assertIn("+[not shown: The file is larger than 10 MB.]", fw1.diff)
        self.assertNotIn("archive holds", "\n".join(fw1.diff))
        self.assertEqual(
            [(item.node.name, item.refused) for item in preview.nodes],
            [("fw1", "The file is larger than 10 MB."), ("spine1", "")],
        )
        lines: list[str] = []
        result = pull(self.remote, self.user, {}, sha, lines.append)
        self.assertEqual(result.versions, ["spine1 v2"])
        self.assertEqual(result.ignored, ["configs/fw1/"])
        self.assertEqual(
            result.ignored_text, "Ignored: configs/fw1/ (The file is larger than 10 MB.)."
        )
        self.assertIn("configs/fw1/ ignored: The file is larger than 10 MB.", lines)
        self.assertFalse(any("no router or firewall" in line for line in lines), lines)
        self.assertEqual(self.nodes["fw1"].configs.count(), 1)

    def test_pull_summary_names_the_ignored_files(self) -> None:
        """The summary of a pull names each ignored file and why, even when no configuration
        changed (O10, B2-5): a folder past the limits, a file of no router or firewall."""
        sha = self.repo.commit(
            {
                "evpn-fabric/configs/fw1/big.conf": bytes(11 * 1024 * 1024),
                "evpn-fabric/configs/leaf3.cfg": "hostname leaf3\n",
            }
        )
        operation = Operation.objects.create(
            kind="git_pull",
            lab=self.lab,
            user=self.user,
            options={"resolutions": {}, "expected_remote_head": sha},
        )
        run_operation(operation)
        self.assertEqual(operation.status, "succeeded", operation.log)
        self.assertEqual(
            operation.summary,
            f"Pulled 1 commit. No configuration changes, the lab is now at {sha[:7]}. "
            "Ignored: configs/fw1/ (The file is "
            "larger than 10 MB.), configs/leaf3.cfg (no router or firewall of the lab).",
        )

    def test_pull_warns_about_non_ascii(self) -> None:
        """A pulled FortiGate version with an em dash is kept and warned about."""
        Template.objects.filter(pk=self.nodes["fw1"].template_id).update(
            kind=Template.Kind.FORTINET_FORTIGATE
        )
        sha = self.repo.commit({"evpn-fabric/configs/fw1.cfg": "# fw1 — edge\nconfig system\n"})
        operation = Operation.objects.create(
            kind="git_pull",
            lab=self.lab,
            user=self.user,
            options={"resolutions": {}, "expected_remote_head": sha},
        )
        run_operation(operation)
        self.assertEqual(operation.status, "succeeded", operation.log)
        version = self.nodes["fw1"].configs.order_by("-version").first()
        self.assertEqual(version.content, "# fw1 — edge\nconfig system\n")
        self.assertIn(
            f"fw1 v{version.version} contains non-ASCII characters (line 1: # fw1 — edge)",
            operation.summary,
        )
        operation.refresh_from_db()
        self.assertIn("warning: fw1 v", operation.log)

    def test_every_version_deleted(self) -> None:
        """Every version of a pushed node deleted: changed in the repository, pulled back."""
        for config in self.nodes["spine1"].configs.all():
            delete_version(config)
        fetch(self.remote)
        self.assertEqual(self.statuses()["spine1"], "remote", "not a false in sync")
        preview = pull_preview(self.remote)
        self.assertFalse(preview.moved)
        self.assertTrue(preview.can_pull)
        self.assertEqual(
            [(item.node.name, item.next_version) for item in preview.nodes], [("spine1", 1)]
        )
        self.assertIn("+bgp 1", "\n".join(preview.nodes[0].diff))
        result = pull(self.remote, self.user, {}, preview.remote_head)
        self.assertEqual(result.versions, ["spine1 v1"])
        config = NodeConfig.objects.get(node=self.nodes["spine1"])
        self.assertEqual((config.origin, config.content), ("git", "hostname spine1\nbgp 1\n"))
        self.assertEqual(config.git_commit, preview.remote_head)
        self.assertEqual(self.statuses()["spine1"], "sync")
        self.assertFalse(pull_preview(self.remote).can_pull, "nothing more to pull")

    def test_every_version_deleted_with_new_commits(self) -> None:
        """A node with no version keeps its repository file in a pull of other changes."""
        for config in self.nodes["spine1"].configs.all():
            delete_version(config)
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "spine2")
        preview = pull_preview(self.remote)
        self.assertEqual([item.node.name for item in preview.nodes], ["spine1", "spine2"])
        result = pull(self.remote, self.user, {}, sha)
        self.assertEqual(result.versions, ["spine1 v1", "spine2 v1"])

    def test_moved_since_preview_refused(self) -> None:
        """The repository moved since the preview: refused, nothing written."""
        first = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "a\n"}, "one")
        self.repo.commit({"evpn-fabric/configs/spine2.cfg": "b\n"}, "two")
        with self.assertRaises(GitError):
            pull(self.remote, self.user, {}, first)
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists())

    def test_rebase_other_files(self) -> None:
        """Local commit and repository commit touching other files: NetStudio's on top."""
        self.version("spine1", "hostname spine1\nbgp 2\n")
        local = self.commit_all(push_after=False)
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "spine2")
        preview = pull_preview(self.remote)
        self.assertEqual(preview.conflicts, [])
        result = pull(self.remote, self.user, {}, sha)
        self.assertEqual(result.versions, ["spine2 v1"])
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.ahead, 1)
        path = workdir(self.remote)
        parent = git("rev-parse", "HEAD~1", cwd=path).strip()
        self.assertEqual(parent, sha, "NetStudio's commit rebased on the repository")
        rebased = git("rev-parse", "HEAD", cwd=path).strip()
        self.assertNotEqual(rebased, local.sha)
        spine1 = self.nodes["spine1"].configs.order_by("-version").first()
        self.assertEqual(spine1.git_commit, rebased, "the version follows its rebased commit")
        push(self.remote, self.user)
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1\nbgp 2\n")
        self.assertEqual(self.remote_file("configs/spine2.cfg"), "hostname spine2\n")

    def same_second(self):
        """Make every NetStudio commit carry one author date (two commits in one second)."""
        base_env = run.base_env
        return mock.patch.object(
            run, "base_env", lambda: {**base_env(), "GIT_AUTHOR_DATE": "1761600000 +0000"}
        )

    def test_rebase_same_message_same_second(self) -> None:
        """Two local commits, same message, same second: each version follows its own commit."""
        with self.same_second():
            v2 = self.version("spine1", "hostname spine1\nbgp 2\n")
            self.commit_all(push_after=False, message="evpn-fabric: configs")
            v3 = self.version("spine1", "hostname spine1\nbgp 3\n")
            self.commit_all(push_after=False, message="evpn-fabric: configs")
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "spine2")
        pull(self.remote, self.user, {}, sha)
        path = workdir(self.remote)
        first, second = git("rev-list", "--reverse", f"{sha}..HEAD", cwd=path).split()
        v2.refresh_from_db()
        v3.refresh_from_db()
        self.assertEqual((v2.git_commit, v3.git_commit), (first, second))

    def test_rebase_same_message_same_second_one_dropped(self) -> None:
        """Same message and second, the first commit dropped by the rebase (repository taken):
        its version loses its commit, the other one follows the rebased commit."""
        with self.same_second():
            spine1 = self.version("spine1", "hostname spine1-ns\nbgp 1\n")
            self.commit_all(push_after=False, message="evpn-fabric: configs")
            spine2 = self.version("spine2", "hostname spine2-ns\n")
            self.commit_all(push_after=False, message="evpn-fabric: configs")
        sha = self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1\nbgp 9\n"})
        pull(self.remote, self.user, {"spine1": REPOSITORY}, sha)
        path = workdir(self.remote)
        rebased = git("rev-list", f"{sha}..HEAD", cwd=path).split()
        spine1.refresh_from_db()
        spine2.refresh_from_db()
        self.assertEqual(len(rebased), 1, "the spine1 commit became empty and was dropped")
        self.assertEqual((spine1.git_commit, spine2.git_commit), ("", rebased[0]))

    def conflict(self) -> str:
        """NetStudio and the repository both change spine1 (different lines): the remote sha."""
        self.version("spine1", "hostname spine1-ns\nbgp 1\n")
        self.commit_all(push_after=False)
        return self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1\nbgp 9\n"})

    def test_conflict_listed(self) -> None:
        """A file changed on both sides is a conflict even when git could merge the lines."""
        sha = self.conflict()
        preview = pull_preview(self.remote)
        self.assertEqual(preview.remote_head, sha)
        self.assertEqual([item.node.name for item in preview.conflicts], ["spine1"])
        self.assertEqual(preview.conflicts[0].badge[1], "Changed on both sides")

    def test_conflict_take_repository(self) -> None:
        """Take the repository version: new version origin Git; the local commit is dropped."""
        sha = self.conflict()
        result = pull(self.remote, self.user, {"spine1": REPOSITORY}, sha)
        self.assertEqual(result.versions, ["spine1 v3"])
        latest = self.nodes["spine1"].configs.order_by("-version").first()
        self.assertEqual(config_bytes(latest), b"hostname spine1\nbgp 9\n")
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.ahead, 0, "the commit became empty and was dropped")
        dropped = self.nodes["spine1"].configs.get(version=2)
        self.assertEqual(dropped.git_commit, "", "its commit never reached the repository")
        self.assertEqual(self.statuses()["spine1"], "sync")

    def test_conflict_keep_netstudio(self) -> None:
        """Keep the NetStudio version: no new version, the commit is pushed on top."""
        sha = self.conflict()
        result = pull(self.remote, self.user, {"spine1": NETSTUDIO}, sha)
        self.assertEqual(result.versions, [])
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.ahead, 1)
        push(self.remote, self.user)
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1-ns\nbgp 1\n")

    def test_failed_rebase_aborted(self) -> None:
        """Any other failure aborts the rebase: nothing is written."""
        sha = self.conflict()
        head = git("rev-parse", "HEAD", cwd=workdir(self.remote)).strip()
        from apps.gitsync.services import pull as pull_module

        with (
            mock.patch.object(pull_module, "_resolve", side_effect=GitError("boom")),
            self.assertRaises(GitError),
        ):
            pull(self.remote, self.user, {"spine1": REPOSITORY}, sha)
        self.assertEqual(git("rev-parse", "HEAD", cwd=workdir(self.remote)).strip(), head)
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists())

    def test_missing_working_copy(self) -> None:
        """A missing working copy is cloned again: unpushed commits lost, configurations kept."""
        self.version("spine1", "hostname spine1 v2\n")
        self.commit_all(push_after=False)
        shutil.rmtree(workdir(self.remote))
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.ahead, 0)
        self.assertEqual(self.statuses()["spine1"], "local", "shown as changed in NetStudio")
        result = self.commit_all()
        self.assertEqual(result.committed, ["fw1 v1", "spine1 v2"][1:])
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1 v2\n")

    def test_first_pull_of_an_existing_folder(self) -> None:
        """Linked to a repository that has the lab: the first pull brings every file."""
        GitRemote.objects.filter(pk=self.remote.pk).delete()
        NodeConfig.objects.all().delete()
        repo = BareRepo()
        self.addCleanup(repo.cleanup)
        sha = repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "init")
        shutil.rmtree(workdir(self.remote), ignore_errors=True)
        remote = link(self.lab, repo.url)
        result = pull(remote, self.user, {}, pull_preview(remote).remote_head)
        self.assertEqual(result.versions, ["spine2 v1"])
        self.assertEqual(NodeConfig.objects.get(node__lab=self.lab).git_commit, sha)


class InterruptedPullTests(GitOperationCase):
    """A pull that stops after it moved the working copy (fast-forward or rebase) and before
    it saved what it pulled: the worker died, or an error came in between. The next preview,
    pull or commit puts the working copy back where it was, so the repository change is
    offered again and never overwritten by a commit of NetStudio."""

    def setUp(self) -> None:
        """NetStudio committed and pushed spine1 and fw1."""
        super().setUp()
        self.version("spine1", "hostname spine1\nbgp 1\n")
        self.version("fw1", make_tar(FW1_FILES))
        self.commit_all()

    def interrupted_pull(self, sha: str, resolutions: dict | None = None) -> None:
        """Run a pull that fails right after it moved HEAD."""
        from apps.gitsync.services import pull as pull_module

        with (
            mock.patch.object(pull_module, "latest_versions", side_effect=RuntimeError("died")),
            self.assertRaises(RuntimeError),
        ):
            pull(self.remote, self.user, resolutions or {}, sha)

    def test_commit_after_an_interrupted_fast_forward(self) -> None:
        sha = self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1\nbgp 9\n"})
        self.interrupted_pull(sha)
        # NetStudio changes spine1 and commits with a push: the repository change must not go.
        self.version("spine1", "hostname spine1\nbgp 2\n")
        result = self.commit_all()
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1\nbgp 9\n")
        self.assertIn("pull", result.push_error.lower())
        preview = pull_preview(self.remote)
        self.assertEqual([item.node.name for item in preview.conflicts], ["spine1"])
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.pull_from, "")

    def test_preview_and_pull_after_an_interrupted_fast_forward(self) -> None:
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "spine2")
        self.interrupted_pull(sha)
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists())
        preview = pull_preview(self.remote)
        self.assertTrue(preview.moved, "the commits are offered again")
        self.assertEqual([item.node.name for item in preview.nodes], ["spine2"])
        result = pull(self.remote, self.user, {}, sha)
        self.assertEqual(result.versions, ["spine2 v1"])
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.base_head, self.remote.pull_from), (sha, ""))

    def test_pull_after_an_interrupted_rebase(self) -> None:
        """The rebased commits are dropped with the versions they would have moved to: the
        versions keep their commit, and the pull done again rebases and remaps them."""
        self.version("spine1", "hostname spine1\nbgp 2\n")
        local = self.commit_all(push_after=False)
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "spine2")
        self.interrupted_pull(sha)
        spine1 = self.nodes["spine1"].configs.order_by("-version").first()
        self.assertEqual(spine1.git_commit, local.sha, "the remap was not kept")
        preview = pull_preview(self.remote)
        self.assertEqual(git("rev-parse", "HEAD", cwd=workdir(self.remote)).strip(), local.sha)
        self.assertEqual([item.node.name for item in preview.nodes], ["spine2"])
        pull(self.remote, self.user, {}, sha)
        spine1.refresh_from_db()
        head = git("rev-parse", "HEAD", cwd=workdir(self.remote)).strip()
        self.assertEqual(spine1.git_commit, head)
        push(self.remote, self.user)
        self.assertEqual(self.remote_file("configs/spine1.cfg"), "hostname spine1\nbgp 2\n")
        self.assertEqual(self.remote_file("configs/spine2.cfg"), "hostname spine2\n")


class InterruptedFirstPullTests(GitOperationCase):
    """A first pull into a working copy with no commit, interrupted: back to no commit."""

    def test_first_pull_from_an_empty_working_copy(self) -> None:
        pull_preview(self.remote)  # the working copy, made while the branch did not exist
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "init")
        from apps.gitsync.services import pull as pull_module

        with (
            mock.patch.object(pull_module, "latest_versions", side_effect=RuntimeError("died")),
            self.assertRaises(RuntimeError),
        ):
            pull(self.remote, self.user, {}, sha)
        preview = pull_preview(self.remote)
        path = workdir(self.remote)
        self.assertEqual(git("for-each-ref", "refs/heads/", cwd=path), "", "no commit again")
        self.assertEqual([item.node.name for item in preview.nodes], ["spine2"])
        self.assertEqual(pull(self.remote, self.user, {}, sha).versions, ["spine2 v1"])


class RootFolderTests(GitOperationCase):
    """A lab linked to the root of the repository (empty folder)."""

    def test_pull_then_commit_at_the_root(self) -> None:
        """A repository with ``configs/<node>.cfg`` at its root: pull reads them, commit writes
        ``configs/`` and ``<lab>.clab.yml`` there, and leaves the other files alone."""
        GitRemote.objects.filter(pk=self.remote.pk).delete()
        shutil.rmtree(workdir(self.remote), ignore_errors=True)
        repo = BareRepo()
        self.addCleanup(repo.cleanup)
        sha = repo.commit(
            {
                "configs/spine1.cfg": "hostname spine1\n",
                "configs/fw1/policy.conf": "policy 1\n",
                "topology.clab.yml": "name: by-hand\n",
                "labs/other/configs/spine2.cfg": "not this lab\n",
            },
            "init",
        )
        remote = link(self.lab, repo.url, folder="")
        self.assertEqual(remote.pathspecs, ["configs", "files", "evpn-fabric.clab.yml"])
        self.assertEqual(remote.sparse_dirs, ["configs", "files"])
        preview = pull_preview(remote)
        self.assertEqual([item.node.name for item in preview.nodes], ["fw1", "spine1"])
        result = pull(remote, self.user, {}, preview.remote_head)
        self.assertEqual(result.versions, ["fw1 v1", "spine1 v1"])
        self.assertEqual(NodeConfig.objects.get(node=self.nodes["spine1"]).git_commit, sha)
        self.nodes = {node.name: node for node in self.lab.nodes.all()}
        self.version("spine1", "hostname spine1\nbgp 1\n")
        self.version("spine2", "hostname spine2\n")
        result = commit(
            remote,
            self.user,
            [
                (self.nodes[name], self.nodes[name].configs.order_by("-version").first())
                for name in ("spine1", "spine2")
            ],
            "root",
            True,
        )
        self.assertEqual(result.committed, ["spine1 v2", "spine2 v1"])
        show = lambda name: git("show", f"main:{name}", cwd=repo.bare)  # noqa: E731
        self.assertEqual(show("configs/spine1.cfg"), "hostname spine1\nbgp 1\n")
        self.assertEqual(show("configs/spine2.cfg"), "hostname spine2\n")
        self.assertIn("name: evpn-fabric", show("evpn-fabric.clab.yml"))
        self.assertEqual(show("topology.clab.yml"), "name: by-hand\n")
        self.assertEqual(show("labs/other/configs/spine2.cfg"), "not this lab\n")
        changed = git("show", "--name-only", "--format=", "main", cwd=repo.bare).split()
        self.assertEqual(
            sorted(changed), ["configs/spine1.cfg", "configs/spine2.cfg", "evpn-fabric.clab.yml"]
        )
        repo.commit({"configs/spine2.cfg": "hostname spine2\nntp\n"}, "Jane: ntp")
        fetch(remote)
        remote.refresh_from_db()
        self.assertEqual(remote.behind, 1)
        repo.commit({"README.md": "docs\n"}, "docs only")
        fetch(remote)
        remote.refresh_from_db()
        self.assertEqual(remote.behind, 1, "a commit outside configs/ does not count")

    def test_non_root_folder_ignores_the_root(self) -> None:
        """Linked to a folder: ``configs/`` at the root of the repository is not this lab's."""
        sha = self.repo.commit(
            {"configs/spine1.cfg": "root\n", "evpn-fabric/configs/spine2.cfg": "lab\n"}, "x"
        )
        result = pull(self.remote, self.user, {}, pull_preview(self.remote).remote_head)
        self.assertEqual(result.versions, ["spine2 v1"])
        self.assertEqual(NodeConfig.objects.get(node__lab=self.lab).git_commit, sha)


SPINE1 = "hostname spine1\nbgp 1\n"
SPINE2_GIT = "hostname spine2\n! uplink \u2014 to spine1\n"
SPINE2_ASCII = "hostname spine2\n! uplink - to spine1\n"
FW1 = "config system global\n"


class FirstSyncTests(GitOperationCase):
    """Linked at the root of a repository holding the lab, never pulled nor pushed (the
    ``multivendor`` case): a file equal to a saved version is no change."""

    def setUp(self) -> None:
        """Three commits on ``main``; versions saved before the link equal to the head files,
        spine2 then uploaded by hand as an ASCII copy (v2)."""
        super().setUp()
        GitRemote.objects.filter(pk=self.remote.pk).delete()
        shutil.rmtree(workdir(self.remote), ignore_errors=True)
        self.repo.commit({"configs/spine1.cfg": "hostname spine1\n"}, "first")
        self.repo.commit({"configs/spine1.cfg": SPINE1, "configs/spine2.cfg": SPINE2_GIT}, "two")
        self.head = self.repo.commit({"configs/fw1.cfg": FW1, "README.md": "lab\n"}, "three")
        self.version("spine1", SPINE1)
        self.version("spine2", SPINE2_GIT)
        self.version("spine2", SPINE2_ASCII, "ASCII copy")
        self.version("fw1", FW1)
        self.remote = link(self.lab, self.repo.url, folder="")

    def show(self, name: str) -> str:
        """Return a file at the head of ``main`` in the bare repository."""
        return git("show", f"main:{name}", cwd=self.repo.bare)

    def test_status_and_preview_agree(self) -> None:
        """Head file = latest version: in sync; = an older version: changed in NetStudio. The
        preview lists no node; the pull records the commits, no version, the count back to 0."""
        fetch(self.remote)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.behind, 3)
        expected = {"spine1": "sync", "spine2": "local", "fw1": "sync"}
        self.assertEqual(self.statuses(), expected)
        rows = {row.node.name: row for row in commit_rows(self.remote)}
        self.assertEqual(rows["spine2"].status, "local")
        self.assertTrue(rows["spine2"].checked)
        preview = pull_preview(self.remote)
        self.assertTrue(preview.moved)
        self.assertEqual(len(preview.commits), 3)
        self.assertEqual(preview.nodes, [], "nothing to pull for nodes equal to a version")
        operation = Operation.objects.create(
            kind="git_pull",
            lab=self.lab,
            user=self.user,
            options={"resolutions": {}, "expected_remote_head": preview.remote_head},
        )
        run_operation(operation)
        self.assertEqual(operation.status, "succeeded", operation.log)
        self.assertEqual(
            operation.summary,
            f"Pulled 3 commits. No configuration changes, the lab is now at {self.head[:7]}.",
        )
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists())
        self.remote.refresh_from_db()
        self.assertEqual((self.remote.base_head, self.remote.behind), (self.head, 0))
        self.assertEqual(self.statuses(), expected, "the base rule gives the same statuses")

    def test_file_equal_to_no_version(self) -> None:
        """A file equal to no version: changed in the repository (repository checked); with a
        version newer than the link, on both sides (NetStudio checked). Tab = preview."""
        self.version("fw1", "config system global\nset hostname fw1\n")
        sha = self.repo.commit(
            {"configs/spine1.cfg": "hostname spine1\nbgp 9\n", "configs/fw1.cfg": "repo\n"}
        )
        fetch(self.remote)
        self.assertEqual(self.statuses(), {"spine1": "remote", "spine2": "local", "fw1": "both"})
        preview = pull_preview(self.remote)
        found = {item.node.name: (item.badge[1], item.choice) for item in preview.nodes}
        self.assertEqual(
            found,
            {
                "fw1": ("Changed on both sides", NETSTUDIO),
                "spine1": ("Changed in the repository", REPOSITORY),
            },
        )
        self.assertEqual([item.node.name for item in preview.conflicts], ["fw1"])
        result = pull(self.remote, self.user, {"spine1": REPOSITORY, "fw1": NETSTUDIO}, sha)
        self.assertEqual(result.versions, ["spine1 v2"])
        self.assertEqual(self.nodes["fw1"].configs.count(), 2, "kept: no new version")
        self.assertEqual(self.statuses(), {"spine1": "sync", "spine2": "local", "fw1": "local"})
        result = self.commit_all()
        self.assertEqual(result.push_error, "")
        self.assertTrue(result.push.pushed)
        self.assertEqual(self.show("configs/fw1.cfg"), "config system global\nset hostname fw1\n")
        self.assertEqual(self.show("configs/spine2.cfg"), SPINE2_ASCII)

    def test_keep_netstudio_for_a_repository_change(self) -> None:
        """Keep the NetStudio version of a node only the repository changed: no version."""
        sha = self.repo.commit({"configs/spine1.cfg": "hostname spine1\nbgp 9\n"})
        result = pull(self.remote, self.user, {"spine1": NETSTUDIO}, sha)
        self.assertEqual(result.versions, [])
        self.assertEqual(self.statuses()["spine1"], "local")
        self.assertEqual(self.commit_all().committed, ["spine1 v1", "spine2 v2"])
        self.assertEqual(self.show("configs/spine1.cfg"), SPINE1)

    def test_non_ascii_warning_in_the_preview(self) -> None:
        """A VM-based kind: the row of a repository version with non-ASCII warns before the
        pull; another kind does not."""
        Template.objects.filter(pk=self.nodes["fw1"].template_id).update(
            kind=Template.Kind.FORTINET_FORTIGATE
        )
        self.repo.commit(
            {"configs/fw1.cfg": "# fw1 \u2014 edge\n" + FW1, "configs/spine1.cfg": "\u2014\n"}
        )
        preview = pull_preview(self.remote)
        warnings = {item.node.name: item.warning for item in preview.nodes}
        self.assertIn(
            "The repository version of fw1 contains non-ASCII characters (line 1: # fw1",
            warnings["fw1"],
        )
        self.assertEqual(warnings["spine1"], "", "SR Linux reads its file: no console")
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists(), "nothing written")

    def test_commit_and_push_right_after_the_link(self) -> None:
        """The branch moved since NetStudio's copy (a README), its files are versions NetStudio
        knows: the commit goes on the head of the repository and the push is not refused."""
        fetch(self.remote)
        moved = self.repo.commit({"README.md": "docs\n"}, "docs")
        self.assertFalse(push_preview(self.remote).moved)
        result = self.commit_all()
        self.assertEqual(result.committed, ["spine2 v2"])
        self.assertEqual(result.push_error, "")
        self.assertEqual(git("rev-parse", "main~1", cwd=self.repo.bare).strip(), moved)
        self.assertEqual(self.show("configs/spine2.cfg"), SPINE2_ASCII)
        self.remote.refresh_from_db()
        self.assertEqual(self.remote.base_head, result.sha)
        self.assertEqual(self.statuses()["spine2"], "sync")

    def test_push_of_a_waiting_commit_after_the_link(self) -> None:
        """A commit waiting in NetStudio, the branch moved with known files: replayed on top."""
        local = self.commit_all(push_after=False)
        self.assertEqual(local.committed, ["spine2 v2"])
        moved = self.repo.commit({"README.md": "docs\n"}, "docs")
        pushed = push(self.remote, self.user)
        self.assertTrue(pushed.pushed)
        self.assertEqual(git("rev-parse", "main~1", cwd=self.repo.bare).strip(), moved)
        self.assertEqual(self.show("configs/spine2.cfg"), SPINE2_ASCII)
        self.assertEqual(self.show("README.md"), "docs\n")
        version = self.nodes["spine2"].configs.get(version=2)
        head = git("rev-parse", "main", cwd=self.repo.bare).strip()
        self.assertEqual(version.git_commit, head, "the version follows its rebased commit")

    def test_unknown_file_still_refuses_the_push(self) -> None:
        """A repository file equal to no version: pull first, as after a pull."""
        fetch(self.remote)
        self.repo.commit({"configs/spine1.cfg": "hostname spine1 by hand\n"}, "by hand")
        self.assertTrue(push_preview(self.remote).moved)
        result = self.commit_all()
        self.assertEqual(result.committed, ["spine2 v2"])
        self.assertIn("pull", result.push_error.lower())
        self.assertEqual(self.show("configs/spine1.cfg"), "hostname spine1 by hand\n")


class OperationTests(GitOperationCase):
    """Git operations as Activity rows, run by the Celery task."""

    def test_commit_operation(self) -> None:
        """Queued after the transaction, run by the task, title and summary in the activity."""
        spine1 = self.version("spine1", "hostname spine1\n")
        options = {
            "items": [[self.nodes["spine1"].pk, spine1.pk]],
            "message": "evpn-fabric: spine1 v1",
            "push": True,
        }
        with (
            mock.patch("apps.gitsync.tasks.operations.run_git_operation.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            operation = start_git_operation(self.lab, self.user, "git_commit", options)
        delay.assert_called_once_with(operation.pk)
        self.assertEqual(active_git_operation(self.lab), operation)
        with self.assertRaises(GitBusy):
            start_git_operation(self.lab, self.user, "git_push", {})
        self.assertEqual(run_git_operation(operation.pk), "succeeded")
        operation.refresh_from_db()
        sha = spine1.__class__.objects.get(pk=spine1.pk).git_commit[:7]
        self.assertEqual(
            operation.summary, f"Commit {sha} recorded: spine1 v1, topology, pushed to main."
        )
        self.assertEqual(operation_title(operation), f"Git commit and push {sha}: spine1 v1")
        self.assertIn(f"git: commit {sha}", operation.log)
        self.assertIsNone(active_git_operation(self.lab))

    def test_rejected_push_fails_the_operation(self) -> None:
        """Commit recorded, push refused: the operation fails and says why."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        self.repo.commit({"evpn-fabric/configs/spine2.cfg": "x\n"}, "Jane")
        spine1 = self.version("spine1", "hostname spine1 v2\n")
        operation = Operation.objects.create(
            kind="git_commit",
            lab=self.lab,
            user=self.user,
            options={"items": [[self.nodes["spine1"].pk, spine1.pk]], "message": "m", "push": True},
        )
        run_operation(operation)
        self.assertEqual(operation.status, "failed")
        self.assertIn("recorded: spine1 v2. Push refused", operation.summary)
        self.assertIn("not pushed", operation_title(operation))

    def test_declined_push_keeps_the_commit(self) -> None:
        """A hook declines the push: the commit stays recorded and the summary says why."""
        hook = self.repo.bare / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'no push today' >&2\nexit 1\n")
        hook.chmod(0o755)
        spine1 = self.version("spine1", "hostname spine1\n")
        operation = Operation.objects.create(
            kind="git_commit",
            lab=self.lab,
            user=self.user,
            options={"items": [[self.nodes["spine1"].pk, spine1.pk]], "message": "m", "push": True},
        )
        run_operation(operation)
        operation.refresh_from_db()
        spine1.refresh_from_db()
        self.assertTrue(spine1.git_commit, "the commit is recorded in NetStudio")
        self.assertEqual(operation.status, "failed")
        self.assertEqual(operation.options["result"]["commit"], spine1.git_commit[:7])
        self.assertIn(
            "recorded: spine1 v1, topology. Push failed: The server refused", operation.summary
        )
        self.assertIn("pre-receive hook declined", operation.summary)
        self.assertEqual(failed_git_operation(self.lab), operation)

    def test_push_and_pull_operations(self) -> None:
        """Push and pull operations, and a failed one that changes nothing."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all(push_after=False)
        push_op = Operation.objects.create(kind="git_push", lab=self.lab, user=self.user)
        run_operation(push_op)
        self.assertEqual(push_op.status, "succeeded")
        self.assertTrue(push_op.summary.startswith("Pushed to main: (new branch).."))
        self.assertTrue(operation_title(push_op).startswith("Git push (new branch).."))
        sha = self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "s2")
        pull_op = Operation.objects.create(
            kind="git_pull",
            lab=self.lab,
            user=self.user,
            options={"resolutions": {}, "expected_remote_head": sha},
        )
        run_operation(pull_op)
        self.assertEqual(
            pull_op.summary, "Pulled 1 commit: spine2 v1 (origin Git). Used at the next start."
        )
        self.assertEqual(operation_title(pull_op), "Git pull: 1 commit, spine2 v1")
        stale = Operation.objects.create(
            kind="git_pull", lab=self.lab, options={"expected_remote_head": "0" * 40}
        )
        run_operation(stale)
        self.assertEqual(stale.status, "failed")
        self.assertIn("changed since the preview", stale.summary)

    def test_failed_command_logs_the_whole_message(self) -> None:
        """A failed git command: the reason is the summary, the log keeps every line."""
        spine1 = self.version("spine1", "hostname spine1\n")
        stderr = (
            "The following paths and/or pathspecs matched paths that exist\n"
            "outside of your sparse-checkout definition, so will not be\n"
            "updated in the index:\n"
            "evpn-fabric/configs/spine1.cfg\n"
            'hint: Disable this message with "git config set advice.updateSparsePath false"\n'
        )
        operation = Operation.objects.create(
            kind="git_commit",
            lab=self.lab,
            user=self.user,
            options={"items": [[self.nodes["spine1"].pk, spine1.pk]], "message": "m", "push": True},
        )
        error = GitCommandError(explain(stderr), stderr, 1)
        with mock.patch("apps.gitsync.services.operations.commit", side_effect=error):
            run_operation(operation)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertNotIn("hint", operation.summary)
        self.assertIn("outside of your sparse-checkout definition", operation.summary)
        self.assertIn("git: updated in the index:", operation.log)
        self.assertIn("git: evpn-fabric/configs/spine1.cfg", operation.log)
        self.assertEqual(operation_title(operation), "Git commit")
        self.assertEqual(failed_git_operation(self.lab), operation)
        later = Operation.objects.create(kind="git_push", lab=self.lab, user=self.user)
        run_operation(later)
        self.assertIsNone(failed_git_operation(self.lab), "the next one succeeded")

    def test_unlinked_lab(self) -> None:
        """The link removed before the task runs: the operation fails."""
        operation = Operation.objects.create(kind="git_push", lab=self.lab)
        GitRemote.objects.filter(pk=self.remote.pk).delete()
        run_operation(operation)
        self.assertEqual(operation.status, "failed")

    def test_lost_task_fails_past_the_bound(self) -> None:
        """No task ran: past the bound the operation fails and the next one is accepted."""
        with mock.patch("apps.gitsync.tasks.operations.run_git_operation.delay"):
            operation = start_git_operation(self.lab, self.user, "git_push", {})
        now = timezone.now()
        bound = lost_after()
        self.assertEqual(sweep_lost_git_operations(now + bound - timedelta(minutes=1)), [])
        self.assertEqual(
            sweep_lost_git_operations(now + bound + timedelta(minutes=1)), [operation.pk]
        )
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertIn("did not finish", operation.summary)
        self.assertIsNone(active_git_operation(self.lab))
        with mock.patch("apps.gitsync.tasks.operations.run_git_operation.delay"):
            start_git_operation(self.lab, self.user, "git_push", {})
        # The lost task arrives late: it does nothing.
        with mock.patch("apps.gitsync.services.operations.push") as push_mock:
            self.assertEqual(run_git_operation(operation.pk), "failed")
        push_mock.assert_not_called()

    def test_end_of_a_run_keeps_the_sweep_failure(self) -> None:
        """The sweep failed the operation while its task ran: the task does not overwrite it."""
        self.version("spine1", "hostname spine1\n")
        self.commit_all(push_after=False)
        operation = Operation.objects.create(kind="git_push", lab=self.lab, user=self.user)

        def swept_meanwhile(*args, **kwargs):
            sweep_lost_git_operations(timezone.now() + lost_after() * 2)
            return push(*args, **kwargs)

        with mock.patch("apps.gitsync.services.operations.push", side_effect=swept_meanwhile):
            run_operation(operation)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertIn("did not finish", operation.summary)
