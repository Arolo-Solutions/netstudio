"""The steps of a pack folded into groups (services/pack_groups.py)."""

from django.test import SimpleTestCase

from apps.catalog.services import pack_groups


def post(name: str, path: str, **more) -> dict:
    return {"type": "http", "method": "POST", "path": path, "name": name, **more}


SECTION = [
    {"type": "exec", "name": "Account", "container": "c", "cmd": ["a"]},
    {"type": "exec", "name": "Token", "container": "c", "cmd": ["b"]},
    post("Transform a", "/t"),
    post("Transform b", "/t"),
    post("MIB one", "/m", file="mibs/one.my"),
    {
        "type": "foreach",
        "name": "Subscriptions",
        "each": "routers",
        "steps": [
            {"type": "http", "method": "GET", "path": "/d", "keep": [{"name": "device"}]},
            post("Subscribe", "/s"),
        ],
    },
    post("Import model x", "/i", file="x.tgz"),
    post("Import model y", "/i", file="y.tgz"),
]


class SharedWordsTests(SimpleTestCase):
    def test_the_words_every_name_starts_with(self) -> None:
        self.assertEqual(
            pack_groups.shared_words(["Import model x", "Import model y"]), "Import model"
        )
        self.assertEqual(pack_groups.shared_words(["CE: one", "CE: two"]), "CE")
        self.assertEqual(pack_groups.shared_words(["One", "Two"]), "")
        self.assertEqual(pack_groups.shared_words(["One", ""]), "")


class EntriesTests(SimpleTestCase):
    def entries(self, steps=None):
        return pack_groups.entries("s", SECTION if steps is None else steps, {})

    def test_requests_to_the_same_path_fold_and_the_rest_stays(self) -> None:
        got = [(e["kind"], e["numbers"], e["title"], e["count"]) for e in self.entries()]
        self.assertEqual(
            got,
            [
                ("step", "1", "Account", 1),
                ("step", "2", "Token", 1),
                ("group", "3–4", "Transform", 2),
                ("step", "5", "MIB one", 1),
                ("loop", "6", "Subscriptions", 2),
                ("group", "7–8", "Import model", 2),
            ],
        )

    def test_two_commands_in_a_row_never_fold(self) -> None:
        kinds = [e["kind"] for e in self.entries(SECTION[:2])]
        self.assertEqual(kinds, ["step", "step"])

    def test_a_group_without_shared_words_is_named_by_its_request(self) -> None:
        (group,) = self.entries([post("One", "/x"), post("Two", "/x")])
        self.assertEqual(group["title"], "POST /x")

    def test_a_loop_holds_its_steps_and_what_they_keep(self) -> None:
        loop = self.entries()[4]
        self.assertEqual([row["number"] for row in loop["rows"]], ["6.1", "6.2"])
        self.assertEqual((loop["keeps"], loop["each"]), (["device"], "routers"))

    def test_a_group_lists_its_files_once(self) -> None:
        self.assertEqual(self.entries()[5]["files"], ["x.tgz", "y.tgz"])

    def test_keys_are_unique_ids(self) -> None:
        """As the Steps tab writes them: a step is one element, a group or a loop is one more
        than the steps under it."""
        keys = [row["key"] for e in self.entries() for row in e["rows"]]
        keys += [e["key"] for e in self.entries() if e["kind"] != "step"]
        self.assertEqual(len(keys), len(set(keys)), "a group and its first step differ")
        self.assertIn("s-3-group", keys)

    def test_a_deduced_group_says_it_comes_from_the_request(self) -> None:
        groups = [e for e in self.entries() if e["kind"] == "group"]
        self.assertEqual([g["origin"] for g in groups], ["request", "request"])
        self.assertNotIn("origin", self.entries()[0], "a single step has no origin")


class PackGroupTests(SimpleTestCase):
    """``group``: a name the author of the pack sets on steps, display only."""

    def entries(self, steps):
        return [
            (e["kind"], e["numbers"], e["title"], e["count"], e.get("origin"))
            for e in pack_groups.entries("s", steps, {})
        ]

    def test_steps_with_the_same_group_fold_whatever_their_types(self) -> None:
        steps = [
            {"type": "wait", "name": "Up", "container": "c", "group": "Start"},
            {"type": "exec", "name": "Account", "container": "c", "cmd": ["a"], "group": "Start"},
            post("Token", "/t", group=" Start "),
            post("Other", "/o"),
        ]
        self.assertEqual(
            self.entries(steps),
            [("group", "1–3", "Start", 3, "pack"), ("step", "4", "Other", 1, None)],
        )

    def test_the_group_wins_over_the_request(self) -> None:
        """Same request, different groups: two lines; same request after a group: deduced."""
        steps = [
            post("Import a", "/i", group="Models"),
            post("Import b", "/i", group="Models"),
            post("Import c", "/i", group="Extras"),
            post("Import d", "/i"),
            post("Import e", "/i"),
        ]
        self.assertEqual(
            self.entries(steps),
            [
                ("group", "1–2", "Models", 2, "pack"),
                ("step", "3", "Import c", 1, None),
                ("group", "4–5", "Import", 2, "request"),
            ],
        )

    def test_a_group_of_one_step_is_a_step(self) -> None:
        self.assertEqual(
            self.entries([post("One", "/x", group="Solo"), post("Two", "/y")]),
            [("step", "1", "One", 1, None), ("step", "2", "Two", 1, None)],
        )

    def test_a_blank_group_is_no_group(self) -> None:
        steps = [post("A one", "/x", group="  "), post("A two", "/x")]
        self.assertEqual(self.entries(steps), [("group", "1–2", "A", 2, "request")])

    def test_a_loop_is_its_own_line_and_ends_the_group(self) -> None:
        """A foreach with the group of the steps around it stays a loop between two lines;
        the groups of the steps it repeats are not read."""
        loop = {
            "type": "foreach",
            "name": "Devices",
            "each": "routers",
            "group": "Setup",
            "steps": [post("Add a", "/d", group="Setup"), post("Add b", "/d", group="Setup")],
        }
        steps = [post("A", "/a", group="Setup"), post("B", "/b", group="Setup"), loop]
        steps.append(post("C", "/c", group="Setup"))
        got = pack_groups.entries("s", steps, {})
        self.assertEqual(
            [(e["kind"], e["numbers"], e["title"], e.get("origin")) for e in got],
            [("group", "1–2", "Setup", "pack"), ("loop", "3", "Devices", None),
             ("step", "4", "C", None)],
        )  # fmt: skip
        self.assertEqual([row["number"] for row in got[1]["rows"]], ["3.1", "3.2"])


class NarrowedTests(SimpleTestCase):
    def setUp(self) -> None:
        self.found = [
            {"slug": "a", "entries": pack_groups.entries("a", SECTION, {})},
            {"slug": "b", "entries": pack_groups.entries("b", SECTION[:1], {})},
        ]

    def test_by_stack(self) -> None:
        self.assertEqual([s["slug"] for s in pack_groups.narrowed(self.found, "b", "")], ["b"])
        self.assertEqual(pack_groups.narrowed(self.found, "", ""), self.found)

    def test_by_text_keeps_the_steps_that_match_and_opens_their_group(self) -> None:
        (section,) = pack_groups.narrowed(self.found, "", "transform b")
        (group,) = section["entries"]
        self.assertEqual([row["name"] for row in group["rows"]], ["Transform b"])
        self.assertTrue(group["open"])

    def test_by_text_reads_paths_and_files_and_loops(self) -> None:
        def titles(text):
            return [
                e["title"] for s in pack_groups.narrowed(self.found, "", text) for e in s["entries"]
            ]

        self.assertEqual(titles("mibs/ONE"), ["MIB one"])
        self.assertEqual(titles("/s"), ["Subscriptions"])
        self.assertEqual(titles("nothing"), [])
