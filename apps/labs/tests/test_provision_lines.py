"""The steps of an instance as lines with the status of its last run (provision_lines)."""

from django.test import SimpleTestCase

from apps.labs.services import provision_lines


def post(name: str, path: str) -> dict:
    return {"type": "http", "method": "POST", "path": path, "name": name}


def ran(index: str, status: str = "ok", item: str = "", name: str = "") -> dict:
    return {"index": index, "status": status, "item": item, "name": name}


OWN = [{"type": "exec", "name": "Account", "container": "c", "cmd": ["a"]}, post("Token", "/t")]
PACK = [
    post("Transform a", "/x"),
    post("Transform b", "/x"),
    {
        "type": "foreach",
        "name": "Subscriptions",
        "each": "routers",
        "steps": [post("Device", "/d"), post("Subscribe", "/s")],
    },
]


class RunOrderTests(SimpleTestCase):
    def test_a_reader_runs_after_the_tools_it_reads(self) -> None:
        order = provision_lines.run_order(
            ["vpn", "collector", "maestro"], {"vpn": ["collector", "maestro"]}
        )
        self.assertEqual(order, ["collector", "maestro", "vpn"])

    def test_by_name_otherwise_and_a_cycle_does_not_hang(self) -> None:
        self.assertEqual(provision_lines.run_order(["b", "a"], {"a": ["ghost"]}), ["a", "b"])
        cycle = {"a": ["b"], "b": ["a"]}
        self.assertEqual(provision_lines.run_order(["b", "a"], cycle), ["a", "b"])


class OutcomeTests(SimpleTestCase):
    def test_failed_wins_then_done_then_already_there(self) -> None:
        self.assertEqual(provision_lines.outcome(["ok", "failed", "skipped"]), "failed")
        self.assertEqual(provision_lines.outcome(["skipped", "ok"]), "ok")
        self.assertEqual(provision_lines.outcome(["skipped", "skipped"]), "skipped")
        self.assertEqual(provision_lines.outcome([]), "")


class BlocksTests(SimpleTestCase):
    def blocks(self, entries):
        return provision_lines.blocks("s", OWN, [("demo", PACK)], entries)

    def test_the_pack_follows_the_stack_with_absolute_numbers(self) -> None:
        stack, pack = self.blocks([])
        self.assertEqual((stack["title"], stack["start"], stack["end"]), ("Stack", 1, 2))
        self.assertEqual((pack["title"], pack["start"], pack["end"]), ("demo", 3, 5))
        got = [(line["kind"], line["numbers"], line["title"]) for line in pack["lines"]]
        self.assertEqual(got, [("group", "3–4", "Transform"), ("loop", "5", "Subscriptions")])
        self.assertEqual([row["number"] for row in pack["lines"][1]["matrix"]], ["5.1", "5.2"])
        self.assertTrue(all(line["status"] == "" for line in pack["lines"]))

    def test_a_group_takes_the_status_of_its_steps(self) -> None:
        _, pack = self.blocks([ran("3", "skipped"), ran("4", "skipped")])
        group = pack["lines"][0]
        self.assertEqual((group["status"], group["note"]), ("skipped", "already there"))
        _, pack = self.blocks([ran("3", "skipped"), ran("4")])
        group = pack["lines"][0]
        self.assertEqual((group["status"], group["note"]), ("ok", "2"))
        self.assertEqual([row["status"] for row in group["rows"]], ["skipped", "ok"])
        _, pack = self.blocks([ran("3"), ran("4", "failed")])
        self.assertEqual((pack["lines"][0]["status"], pack["lines"][0]["open"]), ("failed", True))
        self.assertTrue(pack["open"])

    def test_a_loop_is_a_matrix_of_its_steps_by_router(self) -> None:
        entries = [
            ran("5.1", item="r1"),
            ran("5.2", "skipped", item="r1"),
            ran("5.1", item="r2"),
            ran("5.2", "failed", item="r2"),
        ]
        loop = self.blocks(entries)[1]["lines"][1]
        self.assertEqual(loop["items"], ["r1", "r2"])
        cells = [(row["number"], row["cells"]) for row in loop["matrix"]]
        self.assertEqual(cells, [("5.1", ["ok", "ok"]), ("5.2", ["skipped", "failed"])])
        self.assertEqual(loop["status"], "failed")
        done = self.blocks([ran("5.1", item="r1"), ran("5.2", item="r1"), ran("5")])
        self.assertEqual(done[1]["lines"][1]["note"], "2 × 1 router")

    def test_a_step_without_a_name_takes_the_one_of_the_run(self) -> None:
        (block,) = provision_lines.blocks(
            "s", [{"type": "wait", "container": "c"}], [], [ran("1", name="Wait the tool")]
        )
        self.assertEqual(block["lines"][0]["title"], "Wait the tool")
        (block,) = provision_lines.blocks("s", [{"type": "wait", "container": "c"}], [], [])
        self.assertEqual(block["lines"][0]["title"], "wait c")

    def test_what_falls_in_no_line(self) -> None:
        entries = [ran("1"), ran("fw-1.2"), ran("9.1", item="r1")]
        self.assertEqual(
            [e["index"] for e in provision_lines.orphans(entries, 5)], ["fw-1.2", "9.1"]
        )

    def test_the_bar_splits_the_stack_and_the_packs(self) -> None:
        self.assertEqual(provision_lines.bar(self.blocks([])), {"own": 2, "packs": 3, "total": 5})
