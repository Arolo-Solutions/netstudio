"""Fields typed as text in the studio: the payload takes the typed value
or the text as typed; a text that cannot be read is a blocking issue on its field, never a
``PayloadError`` for the whole request, and the save is refused while one is left."""

import json
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.labs.models import Node
from apps.labs.services.topology import TopologyInvalid, parse_payload, save_topology, validate
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import link, load_images, make_templates, node, payload


def text_node(**fields) -> dict:
    """A new node ``r1`` with ``fields`` as typed in the studio."""
    return node("new-1", "r1", **fields)


def shape(data: dict) -> list[tuple[str, str]]:
    """The ``(field, code)`` of the shape issues of the first node of ``data``."""
    spec = parse_payload(data).nodes[0]
    return [(field, code) for field, code, _message in spec.shape_issues]


class TextFieldParseTests(SimpleTestCase):
    """``parse_payload`` reads the text of each field the inspector types."""

    def test_text_gives_the_typed_value(self) -> None:
        """The text and the typed value give the same spec."""
        typed = payload(
            [
                text_node(
                    cpu=1.5,
                    memory_mb=2048,
                    env={"A": "1", "B": "x=y"},
                    exec=["echo one", "echo two"],
                    stages={
                        "create": {"wait-for": [{"node": "r2", "stage": "healthy"}]},
                        "configure": {"wait-for": [{"node": "r3", "stage": "create"}]},
                    },
                    startup_delay=30,
                    forwards=[{"id": "new-5", "node_port": 22, "protocol": "tcp"}],
                ),
                node("new-2", "r2"),
            ],
            [link("new-3", "new-1", "e1-1", "new-2", "e1-1", mtu=9000)],
        )
        text = json.loads(json.dumps(typed))
        text["nodes"][0].update(
            cpu=" 1,5 ",
            memory_mb="2048",
            env="A=1\n\n B = x=y \n",
            exec=" echo one \n\n echo two\n",
            stages="r2:healthy\n\nconfigure: r3:create\n",
            startup_delay="30",
        )
        text["nodes"][0]["forwards"][0]["node_port"] = "22"
        text["links"][0]["mtu"] = " 9000 "
        self.assertEqual(parse_payload(text), parse_payload(typed))
        self.assertEqual(parse_payload(text).nodes[0].cpu, Decimal("1.5"))

    def test_blank_text(self) -> None:
        """A blank delay is 0, a blank MTU the default, blank env and exec are empty."""
        data = payload(
            [text_node(startup_delay="  ", env="\n", exec="", stages=""), node("new-2", "r2")],
            [link("new-3", "new-1", "e1-1", "new-2", "e1-1", mtu="")],
        )
        topology = parse_payload(data)
        spec = topology.nodes[0]
        self.assertEqual((spec.startup_delay, spec.env, spec.exec, spec.stages), (0, {}, (), {}))
        self.assertIsNone(topology.links[0].mtu)
        self.assertEqual(spec.shape_issues, ())

    def test_numbers_that_cannot_be_read(self) -> None:
        """Not a number, or a fraction where a whole number is needed: an issue each."""
        data = payload(
            [text_node(cpu="abc", memory_mb=1.5, startup_delay="1.5")],
        )
        self.assertEqual(
            shape(data),
            [
                ("cpu", "not_a_number"),
                ("memory_mb", "not_whole"),
                ("startup_delay", "not_whole"),
            ],
        )
        for value in ("", "NaN", "Infinity", True, None, [1]):
            with self.subTest(value=value):
                self.assertEqual(shape(payload([text_node(cpu=value)])), [("cpu", "not_a_number")])
        spec = parse_payload(data).nodes[0]
        self.assertEqual((spec.cpu, spec.memory_mb, spec.startup_delay), (0, 0, 0))

    def test_env_lines(self) -> None:
        """A line without ``=`` and a name set twice are issues; the other lines are kept."""
        data = payload([text_node(env="A=1\nnoequals\nB=2\nA=3\n=x\n=y")])
        spec = parse_payload(data).nodes[0]
        self.assertEqual(spec.env, {"A": "1", "B": "2", "": "x"})
        self.assertEqual(
            [message for _field, _code, message in spec.shape_issues],
            [
                'Environment: "noequals" is not KEY=value.',
                "Environment: A is set twice.",
                "Environment: (no name) is set twice.",
            ],
        )
        self.assertEqual(
            {code for _field, code, _message in spec.shape_issues},
            {"invalid_env_line", "env_set_twice"},
        )
        self.assertEqual(shape(payload([text_node(env={"A": 1})])), [("env", "invalid_env")])
        self.assertEqual(shape(payload([text_node(env=5)])), [("env", "invalid_env")])

    def test_wait_for_lines(self) -> None:
        """A line that is not ``node:stage`` (or ``own-stage: node:stage``) is an issue."""
        data = payload([text_node(stages="r2:healthy\nr2\nconfigure:r3:create\nr 2:healthy")])
        spec = parse_payload(data).nodes[0]
        self.assertEqual(
            spec.stages, {"create": {"wait-for": [{"node": "r2", "stage": "healthy"}]}}
        )
        self.assertEqual(
            [message for _field, _code, message in spec.shape_issues],
            [
                f'Wait for: "{line}" is not node:stage (or own-stage: node:stage).'
                for line in ("r2", "configure:r3:create", "r 2:healthy")
            ],
        )
        self.assertEqual(shape(payload([text_node(stages=[1])])), [("stages", "invalid_wait_for")])

    def test_exec_and_advanced_shapes(self) -> None:
        """exec that is neither lines nor a list of texts, advanced neither a map nor a text."""
        self.assertEqual(shape(payload([text_node(exec=[1])])), [("exec", "invalid_exec")])
        self.assertEqual(
            shape(payload([text_node(advanced=[1])])), [("advanced", "invalid_advanced")]
        )
        self.assertEqual(
            shape(payload([text_node(advanced="- a list")])), [("advanced", "invalid_advanced")]
        )

    def test_forward_port_and_mtu(self) -> None:
        """A node port or an MTU that is not a whole number: on the rule, on the link."""
        data = payload(
            [
                text_node(forwards=[{"id": "new-5", "node_port": "ssh", "protocol": "tcp"}]),
                node("new-2", "r2"),
            ],
            [link("new-3", "new-1", "e1-1", "new-2", "e1-1", mtu="big")],
        )
        topology = parse_payload(data)
        rule = topology.nodes[0].forwards[0]
        self.assertEqual((rule.node_port, rule.port_error), (0, "Node port: enter a whole number."))
        self.assertEqual(
            topology.links[0].shape_issues, (("mtu", "not_a_number", "MTU: enter a number."),)
        )


class TextFieldValidationTests(TestCase):
    """``validate`` reports each text that cannot be read, blocking, on its field."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates and a draft lab with its images on the host."""
        make_templates()
        cls.user = make_user("ana")
        host = make_host()
        load_images(host)
        cls.lab = make_lab(cls.user, host, name="lab1")

    def issues(self, data: dict) -> dict[tuple[str, str | None], tuple[str, bool]]:
        """``{(target, field): (code, blocking)}`` of the errors of ``data``."""
        result = validate(self.lab, parse_payload(data))
        return {(i.target, i.field): (i.code, i.blocking) for i in result.errors}

    def test_blocking_and_not_checked_further(self) -> None:
        """Only the shape issue, blocking: no range error on top of it."""
        data = payload(
            [
                text_node(
                    cpu="abc",
                    memory_mb="x",
                    startup_delay="soon",
                    env="noequals",
                    stages="r2",
                    forwards=[{"id": "new-5", "node_port": "ssh", "protocol": "tcp"}],
                ),
                node("new-2", "r2"),
            ],
            [link("new-3", "new-1", "e1-1", "new-2", "e1-1", mtu="big")],
        )
        self.assertEqual(
            self.issues(data),
            {
                ("node:new-1", "cpu"): ("not_a_number", True),
                ("node:new-1", "memory_mb"): ("not_a_number", True),
                ("node:new-1", "startup_delay"): ("not_a_number", True),
                ("node:new-1", "env"): ("invalid_env_line", True),
                ("node:new-1", "stages"): ("invalid_wait_for", True),
                ("node:new-1", "forwards.new-5"): ("invalid_forward_port", True),
                ("link:new-3", "mtu"): ("not_a_number", True),
            },
        )

    def test_read_text_is_checked_as_the_typed_value(self) -> None:
        """A text read is checked like the typed value: ranges, names, stage names."""
        data = payload(
            [
                text_node(cpu="0", env="1BAD=x", stages="r9:healthy", startup_delay="-1"),
                node("new-2", "r2"),
            ],
        )
        issues = self.issues(data)
        self.assertEqual(issues[("node:new-1", "cpu")], ("invalid_cpu", True))
        self.assertEqual(issues[("node:new-1", "env")], ("invalid_env_name", False))
        self.assertEqual(issues[("node:new-1", "stages")], ("invalid_stages", False))
        self.assertEqual(issues[("node:new-1", "startup_delay")], ("invalid", True))


class TextFieldSaveTests(TestCase):
    """The save is refused (422) while a text cannot be read, and goes through once fixed."""

    @classmethod
    def setUpTestData(cls) -> None:
        """The templates and a user."""
        make_templates()
        cls.user = make_user("ana")
        cls.host = make_host()
        load_images(cls.host)

    def setUp(self) -> None:
        """A fresh draft lab, the user signed in."""
        self.lab = make_lab(self.user, self.host, name="lab1")
        self.client.force_login(self.user)

    def put(self, data: dict):
        """``PUT /labs/<id>/topology`` with ``data``."""
        url = reverse("labs:topology", args=[self.lab.pk])
        return self.client.put(url, json.dumps(data), content_type="application/json")

    def test_save_refused_then_fixed(self) -> None:
        """422 with the issue on the field, nothing written; the fixed text is saved."""
        data = payload([text_node(env="A=1\nnoequals", cpu="abc")], version=0)
        with self.assertRaises(TopologyInvalid):
            save_topology(self.lab, data, self.user, 0)
        response = self.put(data)
        self.assertEqual(response.status_code, 422)
        body = response.json()
        self.assertEqual(
            {(i["field"], i["code"]) for i in body["errors"]},
            {("env", "invalid_env_line"), ("cpu", "not_a_number")},
        )
        self.assertFalse(Node.objects.filter(lab=self.lab).exists())
        data["nodes"][0].update(env="A=1\nB=2", cpu="1,5", memory_mb="2048", exec="echo up")
        response = self.put(data)
        self.assertEqual(response.status_code, 200, response.content)
        stored = Node.objects.get(lab=self.lab)
        self.assertEqual(
            (stored.env, stored.cpu, stored.memory_mb, stored.exec),
            ({"A": "1", "B": "2"}, Decimal("1.5"), 2048, ["echo up"]),
        )
        self.assertEqual(response.json()["topology"]["nodes"][0]["env"], {"A": "1", "B": "2"})

    def test_validate_counts_the_issue(self) -> None:
        """``POST validate`` counts a text that cannot be read itself (no ``?refused=``)."""
        url = reverse("labs:validate", args=[self.lab.pk])
        data = payload([text_node(stages="nope")])
        body = self.client.post(url, json.dumps(data), content_type="application/json").json()
        self.assertEqual(body["summary"]["errors"], 1)
        self.assertEqual(body["errors"][0]["field"], "stages")
        self.assertTrue(body["errors"][0]["blocks_start"])
