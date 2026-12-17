"""Git commit, push and pull dialogs: both HTMX and full-page paths,
the permissions matrix, the operation followed by the Git bar, the Activity rows."""

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.roles import Role
from apps.catalog.models import Template
from apps.gitsync.models import GitRemote
from apps.gitsync.services.history import make_tar
from apps.gitsync.services.run import GitCommandError, explain
from apps.gitsync.tasks import run_git_operation
from apps.gitsync.tests.helpers import BareRepo, GitTestMixin, git, link, make_git_lab
from apps.labs.models import LabShare, NodeConfig
from apps.labs.services.configs import add_version
from apps.labs.tests.helpers import HTMX, make_user
from apps.operations.models import Operation

DELAY = "apps.gitsync.tasks.operations.run_git_operation.delay"


def triggers(response) -> dict:
    """Return the events of the ``HX-Trigger`` header."""
    return json.loads(response.get("HX-Trigger", "{}"))


class GitDialogTests(GitTestMixin, TestCase):
    """Commit, push and pull from the Configurations tab."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A lab with routers, its owner, a reader and a stranger."""
        cls.lab = make_git_lab()
        cls.owner = cls.lab.owner
        cls.reader = make_user("thomas", Role.VIEWER)
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        cls.stranger = make_user("eve")

    def setUp(self) -> None:
        """Sign in as the owner; an empty bare repository linked to the lab; spine1 v1."""
        self.client.force_login(self.owner)
        self.repo = BareRepo()
        self.addCleanup(self.repo.cleanup)
        self.remote = link(self.lab, self.repo.url)
        self.spine1 = self.lab.nodes.get(name="spine1")
        self.config = add_version(
            self.spine1, b"hostname spine1\n", NodeConfig.Origin.UPLOAD, self.owner, "BGP OK"
        ).config

    def url(self, name: str) -> str:
        """Return the URL of the Git view ``name`` of the lab."""
        return reverse(f"gitsync:{name}", args=[self.lab.pk])

    def linked_now(self) -> None:
        """Date the link after the versions saved so far (they come from before the link)."""
        GitRemote.objects.filter(pk=self.remote.pk).update(created_at=timezone.now())
        self.remote.refresh_from_db()

    def configs_url(self) -> str:
        """Return the Configurations tab on spine1."""
        return reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs&node=spine1"

    def run_queued(self, data: dict, name: str = "commit") -> Operation:
        """Post ``data`` to the dialog ``name``; run the queued task as the worker would."""
        with mock.patch(DELAY) as delay, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url(name), data, **HTMX)
        self.assertEqual(response.status_code, 200)
        delay.assert_called_once()
        operation_id = delay.call_args.args[0]
        run_git_operation(operation_id)
        return Operation.objects.get(pk=operation_id)

    def test_commit_dialog(self) -> None:
        """Rows per router and firewall, latest version checked, message prefilled."""
        response = self.client.get(self.url("commit"), **HTMX)
        self.assertContains(response, 'id="m-git-commit"')
        self.assertContains(response, f'name="node_{self.spine1.pk}"')
        self.assertContains(response, 'value="evpn-fabric: spine1 v1 (BGP OK)"')
        self.assertContains(response, "No saved configuration")
        self.assertNotContains(response, "grafana", msg_prefix="apps have no configuration")
        self.assertContains(response, "Push after commit")

    def test_commit_and_push(self) -> None:
        """Commit and push: tab back with a toast, the bar follows, the activity row."""
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "evpn-fabric: BGP OK",
            "push": "on",
        }
        with mock.patch(DELAY) as delay, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url("commit"), data, **HTMX)
        events = triggers(response)
        self.assertEqual(events["notify"]["message"], "Commit and push started: spine1 v1")
        self.assertEqual(response["HX-Retarget"], "#tab-content")
        self.assertContains(response, "Git commit in progress")
        operation = Operation.objects.get(pk=delay.call_args.args[0])
        self.assertContains(response, f"?watch={operation.pk}")
        run_git_operation(operation.pk)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "succeeded", operation.log)
        response = self.client.get(self.url("status") + f"?watch={operation.pk}", **HTMX)
        events = triggers(response)
        self.assertIn("pushed to main", events["notify"]["message"])
        self.assertIn("lab-action", events)
        self.assertNotContains(response, "?watch=", msg_prefix="the bar stops following")
        sha = git_sha(self.repo)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=activity")
        self.assertContains(response, f"Git commit and push {sha[:7]}: spine1 v1")
        response = self.client.get(self.configs_url())
        self.assertContains(response, f"<code>{sha[:7]}</code>")
        self.assertNotContains(response, 'badge--soft">not pushed')

    def test_failed_commit_says_why(self) -> None:
        """A failed commit: error toast, and the bar keeps the reason after a reload."""
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "evpn-fabric: BGP OK",
            "push": "on",
        }
        stderr = "error: pathspec did not match\nhint: Disable this message with git config\n"
        error = GitCommandError(explain(stderr), stderr, 1)
        with mock.patch("apps.gitsync.services.operations.commit", side_effect=error):
            operation = self.run_queued(data)
        self.assertEqual(operation.status, "failed")
        response = self.client.get(self.url("status") + f"?watch={operation.pk}", **HTMX)
        events = triggers(response)
        self.assertEqual(events["notify"]["status"], "error")
        self.assertEqual(events["notify"]["message"], "error: pathspec did not match")
        response = self.client.get(self.configs_url())
        self.assertContains(response, 'id="git-failed"')
        self.assertContains(response, "Git commit failed")
        self.assertContains(response, "error: pathspec did not match Nothing changed in NetStudio.")
        self.assertNotContains(response, "Disable this message")

    def test_commit_without_push_shows_not_pushed(self) -> None:
        """Unchecked push: the version shows its commit, not pushed; the bar counts it."""
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "m",
        }
        operation = self.run_queued(data)
        self.assertIn("not pushed", operation.summary)
        response = self.client.get(self.configs_url())
        self.assertContains(response, '<span class="badge--soft">not pushed</span>')
        self.assertContains(response, "<b>1</b><span>commit not pushed<small>")
        self.assertContains(response, "1 commit to push")

    def test_commit_invalid(self) -> None:
        """No message: the dialog comes back with the errors (422); no node is allowed."""
        response = self.client.post(self.url("commit"), {"message": ""}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertNotContains(response, "Pick at least one node", status_code=422)
        self.assertContains(response, "Enter a commit message.", status_code=422)
        other = add_version(
            self.lab.nodes.get(name="spine2"), b"x\n", NodeConfig.Origin.UPLOAD
        ).config
        data = {f"node_{self.spine1.pk}": "on", f"version_{self.spine1.pk}": other.pk, "m": 1}
        response = self.client.post(self.url("commit"), {**data, "message": "m"}, **HTMX)
        self.assertContains(response, "Pick a saved version of this node.", status_code=422)
        self.assertFalse(Operation.objects.filter(kind__startswith="git_").exists())

    def test_commit_full_page(self) -> None:
        """Without HTMX: the dialog URL goes to the tab; a post redirects with a message."""
        response = self.client.get(self.url("commit"))
        self.assertRedirects(
            response,
            reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs",
            fetch_redirect_response=False,
        )
        data = {f"node_{self.spine1.pk}": "on", f"version_{self.spine1.pk}": self.config.pk}
        with mock.patch(DELAY), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url("commit"), {**data, "message": "m"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Operation.objects.filter(kind="git_commit").exists())

    def test_one_git_operation_at_a_time(self) -> None:
        """A second Git operation while one runs: refused with a toast; lab actions are free."""
        Operation.objects.create(kind="git_push", lab=self.lab, user=self.owner)
        response = self.client.post(self.url("push"), **HTMX)
        self.assertIn("Another Git operation", triggers(response)["notify"]["message"])
        self.assertEqual(Operation.objects.filter(kind="git_push").count(), 1)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs")
        self.assertContains(response, "Git push in progress")
        self.assertNotContains(response, 'data-action="stop"')  # draft lab: Start offered
        self.assertContains(response, 'data-action="start"')

    def test_push_dialog_and_rejection(self) -> None:
        """The branch moved: the push dialog offers to pull first; a push fails and says why."""
        self.run_queued(
            {
                f"node_{self.spine1.pk}": "on",
                f"version_{self.spine1.pk}": self.config.pk,
                "message": "m",
            }
        )
        self.repo.commit({"evpn-fabric/configs/spine2.cfg": "hostname spine2\n"}, "Jane")
        response = self.client.get(self.url("push"), **HTMX)
        self.assertContains(response, "The branch moved in the repository")
        self.assertContains(response, "Pull first")
        operation = self.run_queued({}, "push")
        self.assertEqual(operation.status, "failed")
        self.assertIn("Push refused", operation.summary)

    def test_push(self) -> None:
        """Commits waiting: listed, pushed."""
        self.run_queued(
            {
                f"node_{self.spine1.pk}": "on",
                f"version_{self.spine1.pk}": self.config.pk,
                "message": "evpn-fabric: spine1",
            }
        )
        response = self.client.get(self.url("push"), **HTMX)
        self.assertContains(response, "1 commit waits in NetStudio.")
        self.assertContains(response, "evpn-fabric: spine1")
        operation = self.run_queued({}, "push")
        self.assertEqual(operation.status, "succeeded")
        self.assertTrue(operation.summary.startswith("Pushed to main"))

    def read_only(self) -> None:
        """Make the last connection test say read only (``can_push`` False)."""
        self.remote.can_push = False
        self.remote.save(update_fields=["can_push"])

    def test_untested_offers_push(self) -> None:
        """Untested (``can_push`` None): "Push after commit" checked and enabled, Push offered."""
        self.assertIsNone(self.remote.can_push)
        response = self.client.get(self.url("commit"), **HTMX)
        self.assertContains(response, 'name="push" id="id_push" checked>')
        self.assertNotContains(response, 'id="git-push-read-only"')
        response = self.client.get(self.configs_url())
        self.assertContains(response, f'hx-get="{self.url("push")}"')

    def test_read_only_commit_dialog(self) -> None:
        """Read only: push unchecked and disabled with the reason; Push disabled everywhere."""
        self.read_only()
        response = self.client.get(self.url("commit"), **HTMX)
        self.assertContains(
            response, 'name="push" id="id_push" disabled aria-describedby="git-push-read-only">'
        )
        self.assertContains(response, "The last connection test found read-only access")
        response = self.client.get(self.configs_url())
        self.assertContains(response, 'disabled title="The last connection test found read-only')
        self.assertNotContains(response, 'data-action="git-push-menu" _="')
        self.assertContains(response, "Git push (read-only access)")
        response = self.client.get(self.url("push"), **HTMX)
        self.assertContains(response, 'id="git-read-only"')
        self.assertContains(response, 'disabled title="Read-only access"')

    def test_read_only_commits_not_pushed_offer_no_push(self) -> None:
        """Read only with commits ahead: the head chip and the bar count them, no push link."""
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "m",
        }
        self.run_queued(data)
        self.read_only()
        response = self.client.get(self.configs_url())
        self.assertContains(response, "1 commit not pushed (read-only access)</a>")
        self.assertNotContains(response, "1 commit to push")
        self.assertContains(response, "<b>1</b><span>commit not pushed (read-only access)<small>")
        self.assertNotContains(
            response, f'hx-get="{self.url("push")}" hx-target="#modal-container"><b>'
        )
        response = self.client.get(self.url("status"), **HTMX)
        self.assertContains(response, "commit not pushed (read-only access)")
        self.assertNotContains(response, f'href="{self.url("push")}"')

    def test_read_only_commit_does_not_push(self) -> None:
        """Read only, push posted anyway: the commit is recorded, no push is attempted."""
        self.read_only()
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "m",
            "push": "on",
        }
        with mock.patch("apps.gitsync.services.commit.push_locked") as push_locked:
            operation = self.run_queued(data)
        push_locked.assert_not_called()
        self.assertFalse(operation.options["push"], "the disabled field ignores the post")
        self.assertEqual(operation.status, "succeeded", operation.log)
        self.assertIn("not pushed", operation.summary)
        refs = git("for-each-ref", cwd=self.repo.bare)
        self.assertEqual(refs, "", "nothing reached the repository")

    def test_read_only_operation_skips_push(self) -> None:
        """A queued commit asking for a push on a read-only link: committed, not pushed."""
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "m",
            "push": "on",
        }
        with mock.patch(DELAY) as delay, self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url("commit"), data, **HTMX)
        self.read_only()
        operation_id = delay.call_args.args[0]
        run_git_operation(operation_id)
        operation = Operation.objects.get(pk=operation_id)
        self.assertEqual(operation.status, "succeeded", operation.log)
        self.assertTrue(operation.summary.endswith("not pushed: read-only access."))
        self.assertIn("push skipped", operation.log)

    def test_read_only_push_refused(self) -> None:
        """Read only: a push post starts nothing; the service refuses without calling git."""
        self.read_only()
        response = self.client.post(self.url("push"), **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.assertIn("read-only access", triggers(response)["notify"]["message"])
        self.assertFalse(Operation.objects.filter(kind="git_push").exists())
        operation = Operation.objects.create(kind="git_push", lab=self.lab, user=self.owner)
        with mock.patch("apps.gitsync.services.push.open_workdir") as open_workdir:
            run_git_operation(operation.pk)
        open_workdir.assert_not_called()
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertIn("read-only access", operation.summary)

    def test_pull_preview_and_pull(self) -> None:
        """Preview with the new commits, node diffs, ignored files; the pull makes versions."""
        fw1 = self.lab.nodes.get(name="fw1")
        add_version(fw1, make_tar([("a.conf", b"a\n")]), NodeConfig.Origin.UPLOAD)
        self.linked_now()
        sha = self.repo.commit(
            {
                "evpn-fabric/configs/spine1.cfg": "hostname spine1\nbgp 9\n",
                "evpn-fabric/configs/leaf3.cfg": "hostname leaf3\n",
                "evpn-fabric/evpn-fabric.clab.yml": "name: evpn-fabric\n",
            },
            "Jane: spine1 timers",
        )
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, "Pull 1 commit from")
        self.assertContains(response, "Jane: spine1 timers")
        self.assertContains(response, "Becomes <b>v2</b>, origin Git")
        self.assertContains(response, '<div class="add">+bgp 9</div>', html=False)
        self.assertContains(response, "<code>configs/leaf3.cfg</code>")
        self.assertContains(response, f'value="{sha}"')
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists(), "nothing written")
        operation = self.run_queued({"expected_remote_head": sha}, "pull")
        self.assertEqual(operation.status, "succeeded", operation.log)
        version = self.spine1.configs.get(version=2)
        comment = f"{sha[:7]} Jane: spine1 timers"
        self.assertEqual((version.origin, version.comment), ("git", comment))
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=activity")
        self.assertContains(response, "Git pull: 1 commit, spine1 v2")

    def test_pull_preview_of_a_refused_folder(self) -> None:
        """A repository folder past the limits: the dialog says the pull ignores it and why,
        never "Becomes v2, origin Git" (O10, B2-5)."""
        fw1 = self.lab.nodes.get(name="fw1")
        add_version(fw1, make_tar([("a.conf", b"a\n")]), NodeConfig.Origin.UPLOAD)
        self.linked_now()
        self.repo.commit({"evpn-fabric/configs/fw1/big.conf": bytes(11 * 1024 * 1024)})
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, 'data-node="fw1"')
        self.assertContains(response, "Ignored by the pull: The file is larger than 10 MB.")
        self.assertContains(response, "[not shown: The file is larger than 10 MB.]")
        self.assertNotContains(response, "The archive holds more than")
        self.assertNotContains(response, "Becomes <b>v2</b>")

    def test_last_version_deleted(self) -> None:
        """Pushed, then its only version deleted: changed in the repository, pullable."""
        data = {
            f"node_{self.spine1.pk}": "on",
            f"version_{self.spine1.pk}": self.config.pk,
            "message": "m",
            "push": "on",
        }
        self.run_queued(data)
        response = self.client.get(self.configs_url())
        self.assertContains(response, '">Git: In sync</span>')
        url = reverse("labs:config-delete", args=[self.lab.pk, self.config.pk])
        response = self.client.post(url, **HTMX)
        self.assertContains(response, "No saved version · template default")
        self.assertContains(response, 'class="badge--amber" title="The repository has a newer file')
        self.assertContains(response, '">Git: Changed in the repository</span>')
        self.assertNotContains(response, '">Git: In sync</span>')
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, "Pull the configurations missing in NetStudio")
        self.assertContains(response, "Becomes <b>v1</b>, origin Git")
        head = self.remote.__class__.objects.get(pk=self.remote.pk).remote_head
        operation = self.run_queued({"expected_remote_head": head}, "pull")
        self.assertEqual(operation.status, "succeeded", operation.log)
        self.assertEqual(
            operation.summary,
            "Pulled from the repository: spine1 v1 (origin Git). Used at the next start.",
        )
        self.assertEqual(self.spine1.configs.get().origin, "git")

    def test_pull_conflict_choice(self) -> None:
        """A conflict offers both choices, the NetStudio one checked; the choice is sent."""
        self.run_queued(
            {
                f"node_{self.spine1.pk}": "on",
                f"version_{self.spine1.pk}": self.config.pk,
                "message": "m",
            }
        )
        self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1 repo\n"}, "Jane")
        add_version(self.spine1, b"hostname spine1 ns\n", NodeConfig.Origin.UPLOAD, self.owner)
        config = self.spine1.configs.order_by("-version").first()
        self.run_queued(
            {
                f"node_{self.spine1.pk}": "on",
                f"version_{self.spine1.pk}": config.pk,
                "message": "m2",
            }
        )
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, "Changed on both sides")
        self.assertContains(response, 'name="resolution_spine1" value="netstudio" checked')
        head = self.remote.__class__.objects.get(pk=self.remote.pk).remote_head
        operation = self.run_queued(
            {"expected_remote_head": head, "resolution_spine1": "netstudio"}, "pull"
        )
        self.assertEqual(operation.options["resolutions"], {"spine1": "netstudio"})
        self.assertEqual(operation.status, "succeeded", operation.log)
        self.assertEqual(self.spine1.configs.count(), 2, "NetStudio version kept: no new one")

    def test_pull_conflict_without_choice_refused(self) -> None:
        """A post with no choice for a node in conflict: the dialog comes back with the error
        on that node (422), nothing starts; the repository is never taken silently."""
        self.run_queued(
            {
                f"node_{self.spine1.pk}": "on",
                f"version_{self.spine1.pk}": self.config.pk,
                "message": "m",
            }
        )
        self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1 repo\n"}, "Jane")
        add_version(self.spine1, b"hostname spine1 ns\n", NodeConfig.Origin.UPLOAD, self.owner)
        config = self.spine1.configs.order_by("-version").first()
        self.run_queued(
            {
                f"node_{self.spine1.pk}": "on",
                f"version_{self.spine1.pk}": config.pk,
                "message": "m2",
            }
        )
        self.client.get(self.url("pull"), **HTMX)
        head = self.remote.__class__.objects.get(pk=self.remote.pk).remote_head
        for data in ({}, {"resolution_spine1": "mine"}):
            with self.subTest(data=data), mock.patch(DELAY) as delay:
                response = self.client.post(
                    self.url("pull"), {"expected_remote_head": head, **data}, **HTMX
                )
                self.assertEqual(response.status_code, 422)
                self.assertContains(response, 'id="m-git-pull"', status_code=422)
                self.assertContains(
                    response, "Choose the version of spine1 to keep.", status_code=422
                )
                self.assertNotContains(response, 'value="repository" checked', status_code=422)
                # Picking a radio clears the rose border and the error of the group (O10).
                self.assertContains(
                    response,
                    '<div class="ar-choice lab-git-choice" role="radiogroup"'
                    ' aria-label="Version of spine1" _="on change remove @aria-invalid',
                    status_code=422,
                )
                delay.assert_not_called()
        self.assertFalse(Operation.objects.filter(kind="git_pull").exists())
        response = self.client.post(self.url("pull"), {"expected_remote_head": head})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Operation.objects.filter(kind="git_pull").exists())

    def test_pull_dialog_before_the_first_pull(self) -> None:
        """Never pulled, head file = the saved version: "No configuration changes". A file
        equal to no version: a per-node choice and the non-ASCII warning, nothing written."""
        sha = self.repo.commit({"evpn-fabric/configs/spine1.cfg": "hostname spine1\n"}, "Jane")
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, "Pull 1 commit from")
        self.assertContains(response, "No configuration changes")
        self.assertContains(response, f"The pull records the lab at <code>{sha[:7]}</code>")
        self.assertNotContains(response, 'data-node="spine1"')
        fw1 = self.lab.nodes.get(name="fw1")
        Template.objects.filter(pk=fw1.template_id).update(kind=Template.Kind.FORTINET_FORTIGATE)
        add_version(fw1, b"config system global\n", NodeConfig.Origin.UPLOAD)
        self.linked_now()
        self.repo.commit({"evpn-fabric/configs/fw1.cfg": "# edge \u2014 fw1\n"}, "Jane: fw1")
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, 'data-node="fw1"')
        self.assertContains(response, "Changed in the repository")
        self.assertContains(response, 'name="resolution_fw1" value="repository" checked')
        self.assertContains(response, "Keep the NetStudio version")
        self.assertContains(
            response, "The repository version of fw1 contains non-ASCII characters (line 1:"
        )
        self.assertFalse(NodeConfig.objects.filter(origin="git").exists(), "nothing written")

    def test_pull_invalid_preview(self) -> None:
        """A forged or missing preview head is refused."""
        response = self.client.post(self.url("pull"), {"expected_remote_head": "x"}, **HTMX)
        self.assertEqual(triggers(response)["notify"]["status"], "error")
        self.assertFalse(Operation.objects.filter(kind="git_pull").exists())

    def test_dialog_error(self) -> None:
        """An unreachable repository: the dialog says why."""
        self.remote.url = f"file://{self.repo.root}/missing.git"
        self.remote.save()
        response = self.client.get(self.url("pull"), **HTMX)
        self.assertContains(response, "The repository cannot be read")
        self.assertContains(response, "Repository not found")

    def test_menu_entries(self) -> None:
        """The More menu of a linked lab offers Git pull, commit and push."""
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        for name in ("git-pull-menu", "git-commit-menu", "git-push-menu"):
            self.assertContains(response, f'data-action="{name}"')

    def test_reader(self) -> None:
        """A reader sees no Git action; every dialog is refused (403)."""
        self.client.force_login(self.reader)
        response = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=configs")
        self.assertNotContains(response, 'data-action="git-commit"')
        for name in ("commit", "push", "pull"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(self.url(name), **HTMX).status_code, 403)
                self.assertEqual(self.client.post(self.url(name), **HTMX).status_code, 403)

    def test_stranger(self) -> None:
        """No access to the lab: 404."""
        self.client.force_login(self.stranger)
        for name in ("commit", "push", "pull"):
            with self.subTest(name=name):
                self.assertEqual(self.client.post(self.url(name), **HTMX).status_code, 404)


def git_sha(repo: BareRepo) -> str:
    """Return the head of ``main`` in the bare repository."""
    return git("rev-parse", "main", cwd=repo.bare).strip()
