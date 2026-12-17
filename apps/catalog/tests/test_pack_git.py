"""Packs versioned in their own Git, phase 2: reading a pack from a repository.

The repositories are real, local ones (a work tree pushed to a bare repository read over
``file://``): the network is never used.
"""

import json
import subprocess
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings

from apps.catalog.models import Pack, PackSource, PackVersion
from apps.catalog.services import pack_git
from apps.gitsync.services.errors import GitError

STEP = {"type": "wait", "container": "c"}


def git(cwd, *args):
    """Run git in ``cwd`` with a fixed identity; return its output."""
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(cwd),
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


class Repo:
    """A bare repository with a work tree to commit into."""

    def __init__(self, root: Path) -> None:
        self.bare = root / "origin.git"
        self.work = root / "work"
        #: The stacks a pack of this repository is written for.
        self.stacks = ["prelude-collector"]
        self.work.mkdir()
        git(root, "init", "--bare", "--quiet", "-b", "main", str(self.bare))
        git(self.bare, "config", "uploadpack.allowAnySHA1InWant", "true")
        git(self.work, "init", "--quiet", "-b", "main")
        git(self.work, "remote", "add", "origin", str(self.bare))

    @property
    def url(self) -> str:
        return f"file://{self.bare}"

    def pack(
        self, folder: str, name: str, steps=(STEP,), files=None, description="d", stacks=None
    ) -> None:
        base = self.work / folder if folder else self.work
        (base / "files").mkdir(parents=True, exist_ok=True)
        meta = {
            "name": name,
            "description": description,
            "stacks": self.stacks if stacks is None else stacks,
            "steps": list(steps),
        }
        (base / "pack.json").write_text(json.dumps(meta))
        for file_name, text in (files or {}).items():
            target = base / "files" / file_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def commit(self, message="c", tag=None, branch="main") -> str:
        git(self.work, "add", "-A")
        git(self.work, "commit", "--quiet", "-m", message)
        if tag:
            git(self.work, "tag", "-a", tag, "-m", tag)
        git(self.work, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", "--tags")
        return git(self.work, "rev-parse", "HEAD")


class GitCase(TestCase):
    """A temporary git work folder and a source that points to a local repository."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        override = override_settings(GIT_WORKDIR=self.root / "workdir")
        override.enable()
        self.addCleanup(override.disable)
        self.repo = Repo(self.root)

    def source(self, **kw) -> PackSource:
        return PackSource.objects.create(
            name="s", url=self.repo.url, auth=PackSource.Auth.NONE, **kw
        )


class RefsTests(GitCase):
    def test_lists_branches_and_tags_with_the_commit_of_an_annotated_tag(self) -> None:
        self.repo.pack("", "P")
        first = self.repo.commit(tag="v1.0")
        self.repo.pack("", "P", files={"a": "2"})
        second = self.repo.commit(tag="v1.10")
        source = self.source()
        refs = pack_git.list_refs(source)
        self.assertEqual(refs["branches"], {"main": second})
        self.assertEqual(list(refs["tags"]), ["v1.10", "v1.0"], "newest number first")
        self.assertEqual(refs["tags"]["v1.0"], first, "the commit, not the tag object")
        source.refresh_from_db()
        self.assertEqual(source.refs, refs)
        self.assertIsNotNone(source.fetched_at)

    def test_resolve_commit_tag_branch_and_unknown(self) -> None:
        self.repo.pack("", "P")
        sha = self.repo.commit(tag="v1")
        source = self.source()
        self.assertEqual(pack_git.resolve(source, "v1"), (sha, "tag"))
        self.assertEqual(pack_git.resolve(source, "main"), (sha, "branch"))
        self.assertEqual(pack_git.resolve(source, ""), (sha, "branch"), "the default branch")
        self.assertEqual(pack_git.resolve(source, sha), (sha, "commit"))
        with self.assertRaisesMessage(GitError, "no branch, tag or commit called nope"):
            pack_git.resolve(source, "nope")

    def test_resolve_a_short_commit(self) -> None:
        """NetStudio shows commits short ("4c0b353"): pin accepts what it shows (live: lab 9
        refused "d077bdc"), at a tip, or older in the history of a branch."""
        self.repo.pack("", "P")
        old = self.repo.commit()
        self.repo.pack("", "P", files={"a": "2"})
        tip = self.repo.commit()
        source = self.source()
        self.assertEqual(pack_git.resolve(source, tip[:7]), (tip, "commit"), "a branch tip")
        self.assertEqual(pack_git.resolve(source, old[:8]), (old, "commit"), "in the history")
        with self.assertRaisesMessage(GitError, "no branch, tag or commit called 0000000"):
            pack_git.resolve(source, "0000000")
        with self.assertRaisesMessage(GitError, "no branch, tag or commit called abc12"):
            pack_git.resolve(source, "abc12")

    def test_unreachable_repository_is_kept_as_the_error(self) -> None:
        source = PackSource.objects.create(
            name="x", url=f"file://{self.root}/missing.git", auth=PackSource.Auth.NONE
        )
        with self.assertRaises(GitError):
            pack_git.list_refs(source)
        source.refresh_from_db()
        self.assertTrue(source.last_error)


class ReadTests(GitCase):
    def test_discover_finds_the_folders_with_a_pack_json(self) -> None:
        self.repo.pack("packs/a", "A")
        self.repo.pack("packs/b", "B")
        (self.repo.work / "docs").mkdir()
        (self.repo.work / "docs" / "x.md").write_text("x")
        self.repo.commit()
        self.assertEqual(pack_git.discover(self.source()), ["packs/a", "packs/b"])

    def test_two_packs_share_a_repository(self) -> None:
        self.repo.pack("a", "Alpha", files={"m/one.json": "1"})
        self.repo.pack("b", "Beta", steps=[])
        self.repo.commit()
        source = self.source()
        alpha = pack_git.add_pack(source, "a")
        beta = pack_git.add_pack(source, "b")
        self.assertEqual((alpha.slug, beta.slug), ("alpha", "beta"))
        self.assertEqual(alpha.description, "d")
        version = alpha.versions.get()
        self.assertEqual(version.sections, {"prelude-collector": [STEP]})
        self.assertEqual(
            [(f.name, bytes(f.content)) for f in version.files.all()], [("m/one.json", b"1")]
        )
        self.assertEqual(beta.versions.get().files.count(), 0, "the files of a stay in a")
        self.assertEqual(version.refs, ["main"])

    def test_versions_by_tag_and_commit_keep_their_own_content(self) -> None:
        self.repo.pack("", "P", files={"f": "one"})
        v1 = self.repo.commit(tag="v1")
        self.repo.pack("", "P", steps=[STEP, STEP], files={"f": "two"})
        v2 = self.repo.commit(tag="v2")
        source = self.source()
        pack = pack_git.add_pack(source, "", "v1")
        second = pack_git.read_version(pack, "v2")
        first = pack_git.read_version(pack, "v1")
        self.assertEqual((first.commit, second.commit), (v1, v2))
        self.assertEqual(first.step_count, 1)
        self.assertEqual(second.step_count, 2)
        self.assertEqual(bytes(first.files.get().content), b"one")
        self.assertEqual(bytes(second.files.get().content), b"two")
        by_sha = pack_git.read_version(pack, v1)
        self.assertEqual(by_sha, first, "a commit already read is not read again")
        self.assertEqual(pack.versions.count(), 2)
        self.assertEqual(second.refs, ["v2", "main"])

    def test_an_old_commit_not_read_yet_is_fetched_by_its_sha(self) -> None:
        self.repo.pack("", "P", files={"f": "one"})
        old = self.repo.commit()
        self.repo.pack("", "P", files={"f": "two"})
        self.repo.commit()
        source = self.source()
        pack = pack_git.add_pack(source, "")  # reads the tip
        version = pack_git.read_version(pack, old)
        self.assertEqual(version.commit, old)
        self.assertEqual(bytes(version.files.get().content), b"one")

    def test_a_branch_is_pinned_to_its_commit_when_read(self) -> None:
        self.repo.pack("", "P")
        self.repo.commit()
        self.repo.pack("", "P", steps=[STEP, STEP])
        dev = self.repo.commit(branch="dev")
        pack = pack_git.add_pack(self.source(), "")
        version = pack_git.read_version(pack, "dev")
        self.assertEqual(version.commit, dev)
        self.assertEqual(version.refs, ["dev"])

    def test_refused_packs_say_why_and_save_nothing(self) -> None:
        cases = {
            "no pack.json": lambda: (self.repo.work / "x.txt").write_text("x"),
            "not valid JSON": lambda: (self.repo.work / "pack.json").write_text("{"),
            "name": lambda: (self.repo.work / "pack.json").write_text('{"steps": []}'),
            "step": lambda: (self.repo.work / "pack.json").write_text(
                '{"name": "P", "stacks": ["prelude-collector"], "steps": [{"type": "nope"}]}'
            ),
        }
        for label, prepare in cases.items():
            with self.subTest(label):
                (self.repo.work / "pack.json").unlink(missing_ok=True)
                prepare()
                self.repo.commit(label, branch=label.replace(" ", "-"))
                source = PackSource.objects.create(
                    name=f"s-{label}",
                    url=self.repo.url,
                    auth=PackSource.Auth.NONE,
                    default_ref=label.replace(" ", "-"),
                )
                with self.assertRaises(pack_git.PackRefused) as caught:
                    pack_git.add_pack(source, "")
                self.assertIn(label.split()[-1], str(caught.exception))
                self.assertFalse(Pack.objects.filter(source=source).exists())
                source.refresh_from_db()
                self.assertIn(label.split()[-1], source.last_error)
        self.assertFalse(PackVersion.objects.exists())

    def test_a_bad_file_name_refuses_the_pack(self) -> None:
        self.repo.pack("", "P", files={"a b.txt": "x"})
        self.repo.commit()
        with self.assertRaisesMessage(pack_git.PackRefused, "this file name is not allowed"):
            pack_git.add_pack(self.source(), "")

    def test_add_twice_or_with_a_name_in_use_is_refused(self) -> None:
        self.repo.pack("a", "Same")
        self.repo.pack("b", "Same")
        self.repo.commit()
        source = self.source()
        pack_git.add_pack(source, "a")
        with self.assertRaisesMessage(pack_git.PackRefused, "already a pack"):
            pack_git.add_pack(source, "a")
        with self.assertRaisesMessage(pack_git.PackRefused, "already called Same"):
            pack_git.add_pack(source, "b")

    def test_a_pack_without_source_cannot_be_read(self) -> None:
        with self.assertRaisesMessage(GitError, "no Git source"):
            pack_git.read_version(Pack.objects.create(name="L"))
