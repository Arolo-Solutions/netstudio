"""One pack per demo: a pack holds one section of steps per stack.

``pack.json``: ``{"name", "description", "stacks": {"<stack slug>": {"steps": [...]}}}`` and the
files under ``files/``, shared by the sections. The old layout (``stacks`` a list and one
``steps``) is still read: the same steps for each stack it lists.
"""

import json

from apps.catalog.models import Pack
from apps.catalog.services import pack_git, packs
from apps.catalog.tests.test_pack_git import STEP, GitCase

COLLECTOR = {"type": "wait", "container": "c", "name": "collector step"}
MAESTRO = {"type": "wait", "container": "m", "name": "maestro step"}


def meta(**sections) -> dict:
    """A pack.json with one section per keyword: ``prelude_collector=[steps]``."""
    return {
        "name": "Demo",
        "description": "d",
        "stacks": {slug.replace("_", "-"): {"steps": steps} for slug, steps in sections.items()},
    }


class ParseTests(GitCase):
    def parse(self, data: dict, files=None) -> pack_git.ParsedPack:
        raw = {"pack.json": json.dumps(data).encode()}
        raw.update({f"files/{name}": text.encode() for name, text in (files or {}).items()})
        return pack_git.parse_pack("/", raw)

    def test_sections_by_stack_and_shared_files(self) -> None:
        parsed = self.parse(
            meta(prelude_collector=[COLLECTOR], prelude_maestro=[MAESTRO]), {"a.json": "1"}
        )
        self.assertEqual(
            parsed.sections, {"prelude-collector": [COLLECTOR], "prelude-maestro": [MAESTRO]}
        )
        self.assertEqual(parsed.stacks, ["prelude-collector", "prelude-maestro"])
        self.assertEqual(parsed.files, {"a.json": b"1"})

    def test_a_section_may_have_no_step(self) -> None:
        parsed = self.parse(meta(prelude_collector=[]))
        self.assertEqual(parsed.sections, {"prelude-collector": []})

    def test_the_old_layout_gives_the_same_steps_to_each_stack(self) -> None:
        parsed = self.parse(
            {"name": "Old", "stacks": ["prelude-collector", "prelude-maestro"], "steps": [STEP]}
        )
        self.assertEqual(parsed.sections, {"prelude-collector": [STEP], "prelude-maestro": [STEP]})

    def test_bad_sections_refuse_the_pack_with_the_reason(self) -> None:
        cases = {
            "no stack": ({"name": "P", "stacks": {}}, "at least one"),
            "not an object": ({"name": "P", "stacks": {"prelude-collector": []}}, "an object"),
            "steps not a list": (
                {"name": "P", "stacks": {"prelude-collector": {"steps": {}}}},
                "prelude-collector",
            ),
            "steps beside the sections": (
                {**meta(prelude_collector=[STEP]), "steps": [STEP]},
                "inside the section of each stack",
            ),
            "bad step names its stack": (
                meta(prelude_maestro=[{"type": "nope"}]),
                "stacks.prelude-maestro",
            ),
            "unknown key in a section": (
                {"name": "P", "stacks": {"prelude-collector": {"steps": [], "x": 1}}},
                "prelude-collector",
            ),
        }
        for label, (data, reason) in cases.items():
            with self.subTest(label), self.assertRaisesMessage(pack_git.PackRefused, reason):
                self.parse(data)


class ReadTests(GitCase):
    def write(self, data: dict, folder: str = "demo") -> None:
        base = self.repo.work / folder
        (base / "files").mkdir(parents=True, exist_ok=True)
        (base / "pack.json").write_text(json.dumps(data))

    def test_add_reads_the_sections_and_the_stacks_they_name(self) -> None:
        self.write(meta(prelude_collector=[COLLECTOR], prelude_maestro=[MAESTRO]))
        self.repo.commit()
        pack = pack_git.add_pack(self.source(), "demo")
        version = pack.versions.get()
        self.assertEqual(
            version.sections, {"prelude-collector": [COLLECTOR], "prelude-maestro": [MAESTRO]}
        )
        self.assertEqual(
            {s.slug for s in pack.for_stacks.all()}, {"prelude-collector", "prelude-maestro"}
        )
        collector = pack.for_stacks.get(slug="prelude-collector")
        self.assertEqual(version.steps_for(collector), [COLLECTOR])
        self.assertEqual(version.step_count, 2)

    def test_a_stack_with_no_section_gets_no_step(self) -> None:
        self.write(meta(prelude_collector=[COLLECTOR]))
        self.repo.commit()
        pack = pack_git.add_pack(self.source(), "demo")
        from apps.catalog.models import Stack

        maestro = Stack.objects.get(slug="prelude-maestro")
        self.assertEqual(pack.versions.get().steps_for(maestro), [])

    def test_a_newer_version_with_a_new_section_adds_its_stack(self) -> None:
        self.write(meta(prelude_collector=[COLLECTOR]))
        self.repo.commit(tag="v1")
        pack = pack_git.add_pack(self.source(), "demo", "v1")
        self.write(meta(prelude_collector=[COLLECTOR], prelude_maestro=[MAESTRO]))
        self.repo.commit(tag="v2")
        pack_git.read_version(pack, "v2")
        self.assertEqual(
            {s.slug for s in pack.for_stacks.all()}, {"prelude-collector", "prelude-maestro"}
        )

    def test_a_version_with_an_unknown_stack_is_refused_and_not_saved(self) -> None:
        self.write(meta(prelude_collector=[COLLECTOR]))
        self.repo.commit(tag="v1")
        pack = pack_git.add_pack(self.source(), "demo", "v1")
        self.write(meta(prelude_collector=[COLLECTOR], vision=[MAESTRO]))
        self.repo.commit(tag="v2")
        with self.assertRaisesMessage(pack_git.PackRefused, "no stack called vision"):
            pack_git.read_version(pack, "v2")
        self.assertEqual(pack.versions.count(), 1)

    def test_the_layout_written_back_is_read_the_same(self) -> None:
        self.write(meta(prelude_collector=[COLLECTOR], prelude_maestro=[MAESTRO]))
        self.repo.commit()
        pack = pack_git.add_pack(self.source(), "demo")
        version = pack.versions.get()
        layout = packs.version_layout(pack, version)
        written = json.loads(layout["pack.json"])
        self.assertEqual(
            written["stacks"],
            {"prelude-collector": {"steps": [COLLECTOR]}, "prelude-maestro": {"steps": [MAESTRO]}},
        )
        self.assertNotIn("steps", written)
        self.assertEqual(pack_git.parse_pack("/", layout).sections, version.sections)


class SectionsPageTests(GitCase):
    """The steps of a pack shown one block per stack, in the order of the Templates page."""

    def test_blocks_follow_the_catalog_whatever_the_order_of_the_sections(self) -> None:
        from apps.catalog.services import steps_readonly

        blocks = steps_readonly.sections(
            {
                "prelude-maestro": [MAESTRO],
                "zz-gone": [],
                "prelude-collector": [COLLECTOR, COLLECTOR],
            }
        )
        self.assertEqual(
            [(b["slug"], b["count"]) for b in blocks],
            [("prelude-collector", 2), ("prelude-maestro", 1), ("zz-gone", 0)],
        )
        self.assertEqual(blocks[0]["name"], "Prelude Collector")


class LegacyTests(GitCase):
    """A pack without a Git source keeps one list of steps, for every stack it is written for."""

    def test_legacy_steps_go_to_each_stack_of_the_pack(self) -> None:
        from apps.catalog.models import Stack

        collector = Stack.objects.get(slug="prelude-collector")
        maestro = Stack.objects.get(slug="prelude-maestro")
        pack = Pack.objects.create(name="Kit", steps=[STEP])
        pack.for_stacks.set([collector])
        version = packs.legacy_version(pack)
        self.assertTrue(version.is_legacy)
        self.assertEqual(version.steps_for(collector), [STEP])
        self.assertEqual(version.steps_for(maestro), [])
        self.assertEqual(version.step_count, 1)
        written = json.loads(packs.version_layout(pack, version)["pack.json"])
        self.assertEqual(written["stacks"], {"prelude-collector": {"steps": [STEP]}})


class StepsTableTests(GitCase):
    """The Steps tab of a Git pack page: one row per step, those inside a loop under it, a filter
    per column."""

    def test_rows_and_filters(self) -> None:
        from apps.catalog.services.pack_layout import steps_table

        loop = {"type": "foreach", "name": "each router", "each": "routers", "steps": [STEP]}
        send = {"type": "http", "method": "POST", "path": "/m", "file": "m.json", "name": "M"}
        base = self.repo.work / "demo"
        (base / "files").mkdir(parents=True, exist_ok=True)
        (base / "files" / "m.json").write_text("{}")
        (base / "pack.json").write_text(
            json.dumps(meta(prelude_collector=[send, loop], prelude_maestro=[STEP]))
        )
        self.repo.commit()
        version = pack_git.add_pack(self.source(), "demo").versions.get()
        names = {"prelude-collector": "Collector", "prelude-maestro": "Maestro"}

        def numbers(**wanted):
            return [
                (r["slug"][8:], r["number"]) for r in steps_table(version, names, wanted)["rows"]
            ]

        self.assertEqual(
            numbers(),
            [("collector", "1"), ("collector", "2"), ("collector", "2.1"), ("maestro", "1")],
        )
        self.assertEqual(
            numbers(loops="0"), [("collector", "1"), ("collector", "2"), ("maestro", "1")]
        )
        self.assertEqual(numbers(stack="prelude-maestro"), [("maestro", "1")])
        self.assertEqual(numbers(type="foreach"), [("collector", "2")])
        self.assertEqual(numbers(file="yes"), [("collector", "1")])
        self.assertEqual(numbers(name="/M"), [("collector", "1")])
        keys = [r["key"] for r in steps_table(version, names, {})["rows"]]
        self.assertEqual(
            len(keys), len(set(keys)), "a loop step 2.1 and a step 21 never share an id"
        )
        self.assertIn("prelude-collector-2-1", keys)


class FilesTableTests(GitCase):
    """The Files table of a Git pack page: the folder and the stacks that send each file, and
    one filter per column (name, folder, sent by)."""

    def setUp(self) -> None:
        super().setUp()
        base = self.repo.work / "demo"
        (base / "files" / "mibs").mkdir(parents=True, exist_ok=True)
        (base / "files" / "m.json").write_text("{}")
        (base / "files" / "mibs" / "A.my").write_text("a")
        (base / "files" / "spare.txt").write_text("s")
        send = {"type": "http", "method": "POST", "path": "/x", "file": "m.json"}
        mib = {"type": "http", "method": "POST", "path": "/m", "file": "mibs/A.my"}
        (base / "pack.json").write_text(
            json.dumps(meta(prelude_collector=[send, mib], prelude_maestro=[send]))
        )
        self.repo.commit()
        self.pack = pack_git.add_pack(self.source(), "demo")
        self.version = self.pack.versions.get()
        self.names = {"prelude-collector": "Collector", "prelude-maestro": "Maestro"}

    def table(self, **wanted):
        from apps.catalog.services.pack_layout import file_table

        return file_table(self.version, self.names, wanted)

    def test_rows_folders_and_senders(self) -> None:
        table = self.table()
        rows = {row["file"].name: row for row in table["rows"]}
        self.assertEqual(rows["mibs/A.my"]["folder"], "mibs")
        self.assertEqual(sorted(rows["m.json"]["slugs"]), ["prelude-collector", "prelude-maestro"])
        self.assertEqual(rows["spare.txt"]["slugs"], [])
        self.assertEqual(table["folders"], ["", "mibs"])
        self.assertFalse(table["filtered"])

    def test_each_column_filters(self) -> None:
        def names(**wanted):
            return [row["file"].name for row in self.table(**wanted)["rows"]]

        self.assertEqual(names(name="A.MY"), ["mibs/A.my"])
        self.assertEqual(names(folder=""), ["m.json", "spare.txt"])
        self.assertEqual(names(folder="*"), ["m.json", "mibs/A.my", "spare.txt"])
        self.assertEqual(names(stack="prelude-maestro"), ["m.json"])
        self.assertEqual(names(stack="none"), ["spare.txt"])
        self.assertTrue(self.table(stack="none")["filtered"])

    def test_the_page_filters_and_links_the_repository_folder(self) -> None:
        from django.urls import reverse

        from apps.accounts.roles import Role
        from apps.labs.tests.helpers import make_user

        self.client.force_login(make_user("admin", Role.ADMINISTRATOR))
        url = reverse("packs:detail", args=[self.pack.pk])
        page = self.client.get(url, {"tab": "files", "folder": "mibs"})
        self.assertContains(page, "1 of 3")
        self.assertContains(page, 'name="folder" value="mibs" class="dashboard-filter"')
        self.assertContains(page, 'class="table-filter__toggle text-primary"', count=1)
        self.assertContains(page, "Clear the filters")
        steps = self.client.get(url, {"tab": "steps", "stack": "prelude-maestro"})
        self.assertEqual([s["slug"] for s in steps.context["steps_shown"]], ["prelude-maestro"])
        self.assertContains(steps, '<input type="hidden" name="stack" value="prelude-maestro">')
        self.assertContains(steps, 'id="pack-steps-prelude-maestro"')
        self.assertNotContains(steps, 'id="pack-steps-prelude-collector"')
        self.assertContains(steps, "Clear the filters")
        none = self.client.get(url, {"tab": "steps", "name": "no such step"})
        self.assertContains(none, 'id="pack-steps-none"')


class RepoWebTests(GitCase):
    def test_tree_links_of_gitlab_and_github(self) -> None:
        from apps.catalog.services.pack_sources import repo_web

        gitlab = repo_web("https://git.example.com/demo/packs-netstudio.git")
        self.assertEqual(
            gitlab.tree("v1", "demo"), "https://git.example.com/demo/packs-netstudio/-/tree/v1/demo"
        )
        github = repo_web("git@github.com:arolo/packs.git")
        self.assertEqual(github.tree("main"), "https://github.com/arolo/packs/tree/main")
        self.assertIsNone(repo_web("file:///tmp/x.git"))


FGT_CLI = {
    "type": "cli",
    "commands": ["execute api-user generate-key maestro-api"],
    "keep": [{"from": "regex:New API key: (\\S+)", "name": "token", "secret": True}],
}
FGT = {"api": {"url": "https://${node:mgmt_ip}", "insecure_tls": True}, "steps": [FGT_CLI]}


class TemplateSectionsTests(GitCase):
    """``templates``: a section per node template, run against each node of it (firewall
    provisioning)."""

    def parse(self, data: dict) -> pack_git.ParsedPack:
        return pack_git.parse_pack("/", {"pack.json": json.dumps(data).encode()})

    def test_templates_beside_stacks(self) -> None:
        parsed = self.parse({**meta(prelude_maestro=[MAESTRO]), "templates": {"fortigate": FGT}})
        self.assertEqual(parsed.templates, {"fortigate": FGT})
        self.assertEqual(parsed.sections, {"prelude-maestro": [MAESTRO]})

    def test_a_pack_of_templates_only(self) -> None:
        parsed = self.parse({"name": "Firewalls", "templates": {"fortigate": FGT}})
        self.assertEqual((parsed.sections, parsed.stacks), ({}, []))

    def test_bad_template_sections_say_why(self) -> None:
        cases = {
            "nothing at all": ({"name": "P"}, "at least one"),
            "not an object": ({"name": "P", "templates": []}, "templates is an object"),
            "no api url": (
                {"name": "P", "templates": {"fortigate": {"steps": []}}},
                "templates.fortigate.api",
            ),
            "insecure_tls not a boolean": (
                {"name": "P", "templates": {"fortigate": {
                    **FGT, "api": {"url": "x", "insecure_tls": 1}}}},
                "insecure_tls",
            ),
            "unknown key": (
                {"name": "P", "templates": {"fortigate": {**FGT, "x": 1}}},
                "unknown key: x",
            ),
            "member placeholder": (
                {"name": "P", "templates": {"fortigate": {**FGT, "steps": [
                    {"type": "http", "path": "/x", "body": "${node:app}"}]}}},
                "templates.fortigate",
            ),
            "cli in a stack": (meta(prelude_maestro=[FGT_CLI]), "only in a template section"),
        }  # fmt: skip
        for label, (data, reason) in cases.items():
            with self.subTest(label), self.assertRaisesMessage(pack_git.PackRefused, reason):
                self.parse(data)

    def test_read_keeps_the_template_sections(self) -> None:
        base = self.repo.work / "demo"
        base.mkdir(parents=True, exist_ok=True)
        data = {**meta(prelude_maestro=[MAESTRO]), "templates": {"fortigate": FGT}}
        (base / "pack.json").write_text(json.dumps(data))
        self.repo.commit()
        pack = pack_git.add_pack(self.source(), "demo")
        version = pack.versions.get()
        self.assertEqual(version.template_sections, {"fortigate": FGT})
        written = json.loads(packs.version_layout(pack, version)["pack.json"])
        self.assertEqual(written["templates"], {"fortigate": FGT})
        self.assertEqual(pack_git.parse_pack("/", packs.version_layout(pack, version)).templates,
                         version.template_sections)  # fmt: skip

    def test_an_unknown_template_is_refused(self) -> None:
        base = self.repo.work / "demo"
        base.mkdir(parents=True, exist_ok=True)
        (base / "pack.json").write_text(json.dumps({"name": "P", "templates": {"nope": FGT}}))
        self.repo.commit()
        with self.assertRaisesMessage(pack_git.PackRefused, "no template called nope"):
            pack_git.add_pack(self.source(), "demo")
