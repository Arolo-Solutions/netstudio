"""Packs versioned in their own Git, phase 5: the sources and the Git pack pages."""

import json

from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.models import Pack, PackSource
from apps.catalog.services import pack_git, packs
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_pack_git import STEP, GitCase


class SourcePagesCase(GitCase):
    """An administrator and a local repository with two packs and two tags."""

    def setUp(self) -> None:
        super().setUp()
        self.admin = make_user("admin", Role.ADMINISTRATOR)
        self.client.force_login(self.admin)
        self.repo.pack("a", "Alpha", files={"m.json": "1"})
        self.repo.pack("b", "Beta")
        self.v1 = self.repo.commit(tag="v1")
        self.repo.pack("a", "Alpha", steps=[STEP, STEP], files={"m.json": "2"})
        self.v2 = self.repo.commit(tag="v2")

    def make_source(self) -> PackSource:
        return self.source()


class SourceTests(SourcePagesCase):
    def test_lab_user_refused_everywhere(self) -> None:
        source = self.make_source()
        pack = pack_git.add_pack(source, "a")
        self.client.force_login(make_user("lab", Role.LAB_USER))
        for method, name, args in [
            ("get", "packs:source-new", []),
            ("post", "packs:source-new", []),
            ("get", "packs:source", [source.pk]),
            ("get", "packs:source-edit", [source.pk]),
            ("post", "packs:source-edit", [source.pk]),
            ("post", "packs:source-refresh", [source.pk]),
            ("get", "packs:source-delete", [source.pk]),
            ("post", "packs:source-delete", [source.pk]),
            ("get", "packs:source-preview", [source.pk]),
            ("post", "packs:read-version", [pack.pk]),
            ("post", "packs:move-to-git", [pack.pk]),
        ]:
            with self.subTest(name=name):
                response = getattr(self.client, method)(reverse(name, args=args))
                self.assertEqual(response.status_code, 403)

    def test_add_a_source_without_authentication_and_see_it_listed(self) -> None:
        response = self.client.post(
            reverse("packs:source-new"),
            {"name": "mine", "url": self.repo.url, "default_ref": "main", "auth": "none"},
        )
        source = PackSource.objects.get(name="mine")
        self.assertRedirects(response, reverse("packs:source", args=[source.pk]))
        page = self.client.get(reverse("packs:list"))
        self.assertContains(page, f'id="pack-source-{source.pk}"')
        # Saving reads the source: each folder with a pack.json is a pack.
        self.assertEqual(sorted(source.packs.values_list("name", flat=True)), ["Alpha", "Beta"])
        self.assertContains(page, "Alpha")

    def test_ssh_source_gets_a_key_and_shows_only_the_public_part(self) -> None:
        response = self.client.post(
            reverse("packs:source-new"),
            {
                "name": "ssh",
                "url": "git@example.com:t/p.git",
                "default_ref": "main",
                "auth": "ssh_key",
            },
        )
        source = PackSource.objects.get(name="ssh")
        self.assertRedirects(
            response,
            reverse("packs:source", args=[source.pk]),
            msg_prefix="shows the key",
            fetch_redirect_response=False,
        )
        self.assertTrue(source.ssh_public_key.startswith("ssh-ed25519"))
        self.assertTrue(source.has_secret)
        page = self.client.get(response.url)
        self.assertContains(page, source.ssh_public_key)
        self.assertNotContains(page, "PRIVATE KEY")

    def test_https_token_is_required_encrypted_and_kept_when_left_empty(self) -> None:
        data = {
            "name": "h",
            "url": "https://git.example.com/p.git",
            "default_ref": "main",
            "auth": "https_token",
            "username": "bot",
        }
        bad = self.client.post(reverse("packs:source-new"), data)
        self.assertEqual(bad.status_code, 422)
        self.client.post(reverse("packs:source-new"), {**data, "token": "tok-secret-1"})
        source = PackSource.objects.get(name="h")
        self.assertNotIn("tok-secret-1", source.secret_encrypted)
        self.assertEqual(source.get_secret(), "tok-secret-1")
        page = self.client.get(reverse("packs:source-edit", args=[source.pk]))
        self.assertNotContains(page, "tok-secret-1")
        saved = self.client.post(reverse("packs:source-edit", args=[source.pk]), data)
        self.assertRedirects(saved, reverse("packs:source", args=[source.pk]))
        source.refresh_from_db()
        self.assertEqual(source.get_secret(), "tok-secret-1", "an empty token keeps the stored one")

    def test_bad_url_and_bad_branch_are_refused(self) -> None:
        response = self.client.post(
            reverse("packs:source-new"),
            {"name": "x", "url": "not a url", "default_ref": "a b", "auth": "none"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(PackSource.objects.filter(name="x").exists())

    def test_refresh_lists_refs_or_says_why_not(self) -> None:
        source = self.make_source()
        self.client.post(reverse("packs:source-refresh", args=[source.pk]))
        source.refresh_from_db()
        self.assertEqual(pack_git.ref_names(source), (["v2", "v1"], ["main"]))
        page = self.client.get(reverse("packs:source", args=[source.pk]))
        self.assertContains(page, "2 tags, 1 branch")
        PackSource.objects.filter(pk=source.pk).update(url=f"file://{self.root}/gone.git")
        self.client.post(reverse("packs:source-refresh", args=[source.pk]))
        source.refresh_from_db()
        self.assertTrue(source.last_error)
        self.assertContains(self.client.get(reverse("packs:list")), source.last_error)

    def test_delete_takes_its_packs_unless_a_lab_uses_one(self) -> None:
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host, make_lab

        source = self.make_source()
        alpha = pack_git.add_pack(source, "a")
        pack_git.add_pack(source, "b")
        lab = make_lab(self.admin, make_host())
        lab_packs.add_pack(lab, alpha)
        dialog = self.client.get(
            reverse("packs:source-delete", args=[source.pk]), HTTP_HX_REQUEST="true"
        )
        self.assertContains(dialog, "A lab uses Alpha")
        self.client.post(reverse("packs:source-delete", args=[source.pk]))
        self.assertTrue(PackSource.objects.filter(pk=source.pk).exists())
        lab.pack_links.all().delete()
        self.assertTrue(pack_git.cache_dir(source).exists())
        self.client.post(reverse("packs:source-delete", args=[source.pk]))
        self.assertFalse(PackSource.objects.filter(pk=source.pk).exists())
        self.assertFalse(Pack.objects.exists(), "its packs go with it")
        self.assertFalse(pack_git.cache_dir(source).exists(), "the local copy goes too")


class SourceTableTests(SourcePagesCase):
    """The source page: the repository block, then one table of its folders."""

    def test_repository_block_and_folder_table(self) -> None:
        source = self.make_source()
        pack_git.add_pack(source, "a")
        page = self.client.get(reverse("packs:source", args=[source.pk]))
        self.assertContains(page, 'id="source-repo"')
        self.assertContains(page, 'data-action="pack-howto"')
        self.assertContains(page, 'id="folder-a"')
        self.assertContains(page, 'id="folder-b"')
        self.assertContains(page, ">read<")
        self.assertContains(
            page, ">not read<", msg_prefix="b is not a pack: read failed or not yet"
        )
        self.assertNotContains(page, 'data-action="folder-add"')
        self.assertNotContains(page, 'data-action="pack-remove"')


class SyncTests(SourcePagesCase):
    """Reading a source makes its packs follow its default branch."""

    def read(self, source):
        return self.client.post(reverse("packs:source-refresh", args=[source.pk]), follow=True)

    def test_a_read_adds_each_folder_then_removes_the_gone_ones(self) -> None:
        source = self.make_source()
        page = self.read(source)
        self.assertContains(page, "added Alpha, Beta")
        self.assertEqual(sorted(source.packs.values_list("folder", flat=True)), ["a", "b"])
        self.assertContains(self.read(source), "no pack added or removed")
        import shutil

        shutil.rmtree(self.repo.work / "b")
        self.repo.commit()
        page = self.read(source)
        self.assertContains(page, "removed Beta (gone from the repository)")
        self.assertEqual(list(source.packs.values_list("name", flat=True)), ["Alpha"])

    def test_a_gone_pack_a_lab_uses_is_kept(self) -> None:
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host, make_lab

        source = self.make_source()
        self.read(source)
        beta = Pack.objects.get(name="Beta")
        lab_packs.add_pack(make_lab(self.admin, make_host()), beta)
        import shutil

        shutil.rmtree(self.repo.work / "b")
        self.repo.commit()
        page = self.read(source)
        self.assertContains(page, "kept Beta, gone from the repository but used by a lab")
        self.assertTrue(Pack.objects.filter(pk=beta.pk).exists())
        source_page = self.client.get(reverse("packs:source", args=[source.pk]))
        self.assertContains(source_page, "not on main")

    def test_a_folder_that_cannot_be_added_is_told_and_the_others_are(self) -> None:
        Pack.objects.create(name="Alpha", slug="alpha")
        source = self.make_source()
        page = self.read(source)
        self.assertContains(page, "A pack is already called Alpha.")
        self.assertTrue(source.packs.filter(name="Beta").exists())

    def test_no_add_and_no_remove_for_a_git_pack(self) -> None:
        source = self.make_source()
        self.read(source)
        alpha = Pack.objects.get(name="Alpha")
        page = self.client.get(reverse("packs:list"))
        self.assertNotContains(page, "Add a pack from it")
        self.assertNotContains(page, f'aria-label="Delete {alpha.name}"')
        self.client.post(reverse("packs:delete", args=[alpha.pk]))
        self.assertTrue(Pack.objects.filter(pk=alpha.pk).exists(), "it follows its repository")

    def test_a_pack_whose_folder_is_gone_still_shows(self) -> None:
        source = self.make_source()
        pack = pack_git.add_pack(source, "a")
        Pack.objects.filter(pk=pack.pk).update(folder="old")
        page = self.client.get(reverse("packs:source", args=[source.pk]))
        self.assertContains(page, 'id="folder-old"')
        self.assertContains(page, "not on main")

    def test_a_folder_is_previewed_before_it_is_added(self) -> None:
        source = self.make_source()
        page = self.client.get(reverse("packs:source-preview", args=[source.pk]), {"folder": "a"})
        self.assertContains(page, "Alpha")
        self.assertContains(page, "m.json")
        self.assertContains(page, '<details class="se-card se-card--ro" data-step-type="wait">')
        self.assertNotContains(page, "data-steps-input")
        self.assertFalse(Pack.objects.exists(), "a preview adds nothing")

    def test_the_caret_of_a_folder_reads_it_with_htmx_once(self) -> None:
        """The caret loads the preview partial by htmx on its first click (no fetch in JS)."""
        source = self.make_source()
        page = self.client.get(reverse("packs:source", args=[source.pk]))
        url = reverse("packs:source-preview", args=[source.pk]) + "?folder=a"
        self.assertContains(page, f'hx-get="{url}" hx-trigger="click once"', html=False)
        self.assertContains(page, 'hx-target="#pv-1 .pv-content" hx-indicator="#pv-1"')
        self.assertContains(page, "Reading the repository")
        # NetStudio not answering: a "Try again" line of the server, shown by the JS.
        self.assertContains(
            page, f'data-action="folder-retry" hx-get="{url}" hx-target="#pv-1 .pv-content"'
        )
        self.assertNotContains(page, "data-preview-toggle")

    def test_the_preview_of_a_folder_without_a_pack_says_why(self) -> None:
        source = self.make_source()
        page = self.client.get(reverse("packs:source-preview", args=[source.pk]), {"folder": "no"})
        self.assertContains(page, "there is no pack.json")
        url = reverse("packs:source-preview", args=[source.pk]) + "?folder=no"
        self.assertContains(page, f'hx-get="{url}" hx-target="closest .pv-content">Read it again')

    def test_an_unreadable_repository_is_told(self) -> None:
        source = PackSource.objects.create(
            name="x", url=f"file://{self.root}/gone.git", auth=PackSource.Auth.NONE
        )
        page = self.client.get(reverse("packs:source", args=[source.pk]))
        self.assertContains(page, "The repository cannot be read")


class GitPackPageTests(SourcePagesCase):
    def setUp(self) -> None:
        super().setUp()
        self.source_ = self.make_source()
        self.pack = pack_git.add_pack(self.source_, "a", "v1")
        pack_git.list_refs(self.source_)

    def detail(self, **query):
        return self.client.get(reverse("packs:detail", args=[self.pack.pk]), query)

    def test_page_is_read_only_and_shows_versions_steps_and_files(self) -> None:
        page = self.detail()
        self.assertContains(page, 'class="pg-meta"')
        self.assertContains(page, 'id="pack-version-menu"')
        self.assertNotContains(page, 'id="pack-form"')
        self.assertNotContains(page, 'id="pack-upload"')
        self.assertContains(page, self.v1[:7])
        url = reverse("packs:detail", args=[self.pack.pk])
        self.assertContains(self.client.get(url, {"tab": "versions"}), 'id="pack-versions"')
        self.assertContains(self.client.get(url, {"tab": "files"}), "m.json")
        # The steps are read-only lines of the server, not the editor.
        steps = self.client.get(url, {"tab": "steps"})
        self.assertContains(steps, 'class="pg-type pg-type--wait">Wait</span>')
        self.assertNotContains(steps, "data-steps-input")
        self.assertNotContains(steps, "steps-editor.js")

    def test_a_group_line_says_whether_the_pack_named_it(self) -> None:
        """``group`` on steps: one line named by the pack ("group"); requests to the same path
        without it: one line deduced ("same request")."""
        post = {"type": "http", "method": "POST", "path": "/i"}
        steps = [
            {**STEP, "name": "Up", "group": "Start"},
            {"type": "exec", "container": "c", "cmd": ["a"], "name": "Go", "group": "Start"},
            {**post, "name": "Import a"},
            {**post, "name": "Import b"},
        ]
        self.repo.pack("a", "Alpha", steps=steps, files={"m.json": "3"})
        v3 = self.repo.commit(tag="v3")
        pack_git.read_version(self.pack, "v3")
        page = self.detail(version=v3, tab="steps")
        lines = page.context["steps_shown"][0]["entries"]
        self.assertEqual(
            [(e["title"], e.get("origin")) for e in lines],
            [("Start", "pack"), ("Import", "request")],
        )
        self.assertContains(page, '<span class="pg-origin" title="Named by the pack">group</span>')
        self.assertContains(page, ">same request</span>", count=1)

    def test_read_a_second_version_then_look_at_each(self) -> None:
        response = self.client.post(
            reverse("packs:read-version", args=[self.pack.pk]), {"ref": "v2"}
        )
        self.assertRedirects(
            response,
            reverse("packs:detail", args=[self.pack.pk]) + f"?version={self.v2}",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.pack.versions.count(), 2)
        two = self.detail(version=self.v2)
        self.assertEqual(two.context["shown"].commit, self.v2)
        self.assertEqual(two.context["shown"].step_count, 2)
        one = self.detail(version=self.v1)
        self.assertEqual(one.context["shown"].step_count, 1)
        self.assertContains(self.detail(), '<option value="v2"')

    def test_reading_an_unknown_version_says_why(self) -> None:
        response = self.client.post(
            reverse("packs:read-version", args=[self.pack.pk]), {"ref": "nope"}, follow=True
        )
        self.assertContains(response, "no branch, tag or commit called nope")
        self.assertEqual(self.pack.versions.count(), 1)

    def test_editing_a_git_pack_here_is_refused(self) -> None:
        before = self.pack.name
        self.client.post(reverse("packs:detail", args=[self.pack.pk]), {"name": "Changed"})
        self.pack.refresh_from_db()
        self.assertEqual(self.pack.name, before)
        file = self.pack.versions.get().files.get()
        response = self.client.post(reverse("packs:file-delete", args=[self.pack.pk, file.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(self.pack.versions.get().files.exists())
        response = self.client.post(reverse("packs:file-upload", args=[self.pack.pk]))
        self.assertEqual(response.status_code, 404)

    def test_download_a_file_of_a_version(self) -> None:
        file = self.pack.versions.get().files.get()
        response = self.client.get(reverse("packs:file-download", args=[self.pack.pk, file.pk]))
        self.assertEqual(response.content, b"1")

    def test_the_list_shows_source_folder_and_version(self) -> None:
        page = self.client.get(reverse("packs:list"))
        self.assertContains(page, self.source_.name)
        self.assertContains(page, self.v1[:7])
        group = next(g for g in page.context["groups"] if g.source == self.source_)
        row = next(r for r in group.rows if r["pack"] == self.pack)
        self.assertEqual((row["file_count"], row["step_count"]), (1, 1))


class MoveToGitTests(SourcePagesCase):
    def test_a_pack_with_its_own_content_moves_to_a_source(self) -> None:
        pack = Pack(name="Alpha own", steps=[STEP])
        packs.save_pack(pack)
        packs.put_file(pack, "x.json", b"{}")
        source = self.make_source()
        page = self.client.get(reverse("packs:detail", args=[pack.pk]))
        self.assertContains(page, 'id="pack-move"')
        self.client.post(
            reverse("packs:move-to-git", args=[pack.pk]), {"source": source.pk, "folder": "a"}
        )
        pack.refresh_from_db()
        self.assertEqual((pack.source, pack.folder), (source, "a"))
        self.assertEqual(set(pack.versions.values_list("commit", flat=True)), {"legacy", self.v2})
        self.assertContains(self.client.get(reverse("packs:detail", args=[pack.pk])), "read only")

    def test_the_folder_of_another_pack_is_refused(self) -> None:
        source = self.make_source()
        pack_git.add_pack(source, "a")
        pack = Pack.objects.create(name="Other")
        response = self.client.post(
            reverse("packs:move-to-git", args=[pack.pk]),
            {"source": source.pk, "folder": "a"},
            follow=True,
        )
        self.assertContains(response, "is a pack")
        pack.refresh_from_db()
        self.assertIsNone(pack.source)


class SourceDialogTests(SourcePagesCase):
    """The source is added, edited and deleted in a dialog (htmx), a page otherwise."""

    HX = {"HTTP_HX_REQUEST": "true"}

    def test_add_and_edit_open_as_a_dialog(self) -> None:
        dialog = self.client.get(reverse("packs:source-new"), **self.HX)
        self.assertContains(dialog, 'id="source-modal"')
        self.assertContains(dialog, "Add a source")
        source = self.make_source()
        dialog = self.client.get(reverse("packs:source-edit", args=[source.pk]), **self.HX)
        self.assertContains(dialog, f"Edit {source.name}")
        page = self.client.get(reverse("packs:source-edit", args=[source.pk]))
        self.assertNotContains(page, 'id="source-modal"', msg_prefix="a page without htmx")

    def test_a_saved_dialog_loads_the_page_of_the_source(self) -> None:
        response = self.client.post(
            reverse("packs:source-new"),
            {"name": "mine", "url": self.repo.url, "default_ref": "main", "auth": "none"},
            **self.HX,
        )
        source = PackSource.objects.get(name="mine")
        self.assertEqual(response["HX-Redirect"], reverse("packs:source", args=[source.pk]))

    def test_errors_stay_in_the_dialog(self) -> None:
        response = self.client.post(
            reverse("packs:source-new"),
            {"name": "x", "url": "not a url", "default_ref": "main", "auth": "none"},
            **self.HX,
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, 'id="source-modal"', status_code=422)

    def test_delete_dialog_says_when_packs_block_it(self) -> None:
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host, make_lab

        source = self.make_source()
        lab_packs.add_pack(make_lab(self.admin, make_host()), pack_git.add_pack(source, "a"))
        dialog = self.client.get(reverse("packs:source-delete", args=[source.pk]), **self.HX)
        self.assertContains(dialog, "cannot be deleted yet")
        self.assertNotContains(dialog, "btn-danger")

    def test_delete_through_htmx_loads_the_packs_page(self) -> None:
        source = self.make_source()
        url = reverse("packs:source-delete", args=[source.pk])
        self.assertContains(self.client.get(url, **self.HX), f'hx-post="{url}"')
        response = self.client.post(url, **self.HX)
        self.assertEqual(response["HX-Redirect"], reverse("packs:list"))
        self.assertFalse(PackSource.objects.filter(pk=source.pk).exists())
        page = self.client.get(reverse("packs:list"))
        self.assertContains(page, f"Source {source.name} deleted")

    def test_delete_refused_through_htmx_is_an_error_toast(self) -> None:
        from apps.labs.services import lab_packs
        from apps.labs.tests.helpers import make_host, make_lab

        source = self.make_source()
        lab_packs.add_pack(make_lab(self.admin, make_host()), pack_git.add_pack(source, "a"))
        response = self.client.post(reverse("packs:source-delete", args=[source.pk]), **self.HX)
        self.assertTrue(PackSource.objects.filter(pk=source.pk).exists())
        self.assertNotIn("HX-Redirect", response)
        self.assertEqual(json.loads(response["HX-Trigger"])["notify"]["status"], "error")

    def test_read_again_from_the_list_swaps_the_table(self) -> None:
        source = self.make_source()
        url = reverse("packs:source-refresh", args=[source.pk])
        self.assertContains(self.client.get(reverse("packs:list")), f'hx-post="{url}"')
        response = self.client.post(url, {"next": "list"}, **self.HX)
        self.assertContains(response, 'id="pack-list" hx-swap-oob="true"')
        self.assertContains(response, "Alpha")
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["status"], "success")
        self.assertIn("2 tags, 1 branches", notify["message"])
        PackSource.objects.filter(pk=source.pk).update(url=f"file://{self.root}/gone.git")
        response = self.client.post(url, {"next": "list"}, **self.HX)
        self.assertEqual(json.loads(response["HX-Trigger"])["notify"]["status"], "error")

    def test_read_again_from_the_source_page_loads_it_again(self) -> None:
        source = self.make_source()
        response = self.client.post(reverse("packs:source-refresh", args=[source.pk]), **self.HX)
        self.assertRedirects(
            response, reverse("packs:source", args=[source.pk]), fetch_redirect_response=False
        )
